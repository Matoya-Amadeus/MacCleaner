#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .core_models import (  # noqa: F401
    COMMAND_TIMEOUT_SECONDS, tree_stats_parallel, CleanupTarget, CommandRunner, CommandTimeoutResult, DEFAULT_PUBLIC_ROOTS, DEFAULT_SYSTEM_ROOTS, ExplicitPlanRequiredError, HIGH_RISK_VALUES, MAX_HASH_BYTES, PROFILES, PROTECTIONS, PlanItem, ProbeFacts, ROLLBACK_STRATEGIES, SMALL_TEXT_BACKUP_BYTES, SOURCE_LAYERS, ScanCache, StorageContext, StorageReport, TEXT_BACKUP_SUFFIXES, TRACE_MAX_FILE_BYTES, TRACE_SKIP_DIRS, TRACE_TEXT_SUFFIXES, TargetScan, TraceFinding, TraceReport, _access_blocker, _accounted_size, _allocated_bytes, _cleanup_tree, _compact_trace_text, _denied_reason, _effective_cutoff_seconds, _find_matching_children, _find_non_owner_paths, _first_protected_session_path, _glob_matches, _glob_stats, _is_probably_text_file, _is_relative_to, _iter_trace_files, _match_text, _matches_name, _normalize_trace_text, _protected_session_reason, _read_bundle_id, _read_container_bundle_id, _read_match, _safe_relpath, _sha256_for_file, _shallow_children, _trace_needles, _validate_materialized_output_path, _validated_choice, cleanup_stamp, command_env, expand_path, expand_patterns, file_older_than, human_bytes, move_to_trash, now_iso, plan_item_to_dict, public_display_path, public_note, public_text, remove_path, report_public_roots, tree_stats, unique_trash_path, walk_files,
)


class AuditMixin:

    def trace(self, target_path: Path, keyword: str) -> TraceReport:
        self._validate_runtime_context()
        resolved_target = target_path.expanduser().resolve()
        needles = _trace_needles(resolved_target, keyword)
        findings: list[TraceFinding] = []
        seen: set[tuple[str, str, str, str]] = set()

        def add_finding(
            source_layer: str,
            source: str,
            path: Path,
            matched: str,
            evidence: str,
            reason: str,
            *,
            target_id: str = "",
        ) -> None:
            key = (source_layer, source, str(path), evidence)
            if key in seen:
                return
            seen.add(key)
            findings.append(
                TraceFinding(
                    source_layer=source_layer,
                    source=source,
                    path=str(path),
                    matched=matched,
                    evidence=evidence[:240],
                    reason=reason,
                    target_id=target_id,
                )
            )

        def scan_tree(root: Path, source_layer: str, source: str, reason: str, *, target_prefix: str = "") -> None:
            if not root.exists():
                return
            for candidate in _iter_trace_files(root):
                if candidate.suffix.lower() not in TRACE_TEXT_SUFFIXES and candidate.name not in {
                    "Dockerfile",
                    "Dockerfile.dev",
                    "Dockerfile.local",
                    ".zshrc",
                    ".zprofile",
                    ".bashrc",
                    ".bash_profile",
                    ".profile",
                    "storage.json",
                    "workspace.xml",
                    "recentProjects.xml",
                }:
                    continue
                match = _read_match(candidate, needles)
                if not match:
                    continue
                matched, evidence = match
                target_id = target_prefix or _safe_relpath(candidate, (self.context.home, self.context.root))
                add_finding(source_layer, source, candidate, matched, evidence, reason, target_id=target_id)

        def scan_text_paths(paths: Sequence[Path], source_layer: str, source: str, reason: str) -> None:
            for path in paths:
                if not path.exists():
                    continue
                match = _read_match(path, needles)
                if not match:
                    continue
                matched, evidence = match
                add_finding(source_layer, source, path, matched, evidence, reason, target_id=_safe_relpath(path, (self.context.home, self.context.root)))

        for launch_root in (
            self.context.home / "Library" / "LaunchAgents",
            Path("/Library/LaunchAgents"),
            Path("/Library/LaunchDaemons"),
        ):
            scan_tree(
                launch_root,
                "active_trigger",
                "launch-agent",
                "launch agent or daemon can regenerate this target",
            )
        scan_text_paths(
            [
                self.context.home / ".zshrc",
                self.context.home / ".zprofile",
                self.context.home / ".zlogin",
                self.context.home / ".bashrc",
                self.context.home / ".bash_profile",
                self.context.home / ".profile",
                self.context.home / ".config" / "fish" / "config.fish",
            ],
            "active_trigger",
            "shell-startup",
            "shell startup file can re-create the target",
        )
        if self.runner.which("docker") is not None:
            proc = self.runner.run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Command}}"])
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    matched = _match_text(line, needles)
                    if not matched:
                        continue
                    add_finding(
                        "active_trigger",
                        "docker-container",
                        self.context.root,
                        matched,
                        line.strip()[:240],
                        "docker container history can regenerate the target",
                        target_id="docker:ps",
                    )
            if self.context.profile == "repo-evidence":
                compose_roots = [self.context.root, self.context.home]
                for root in compose_roots:
                    if not root.exists():
                        continue
                    for pattern in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml", "Dockerfile"):
                        for candidate in root.rglob(pattern):
                            match = _read_match(candidate, needles)
                            if not match:
                                continue
                            matched, evidence = match
                            add_finding(
                                "repo_reference",
                                "docker-compose",
                                candidate,
                                matched,
                                evidence,
                                "docker compose or Dockerfile reference can restart the target",
                                target_id=_safe_relpath(candidate, (self.context.home, self.context.root)),
                            )
                            break
        if self.context.profile == "repo-evidence":
            for historical_root in (
                self.context.root / "manifests",
                self.context.root / "reports",
                self.context.root / "graph",
                self.context.root / "knowledge",
                self.context.root / "config",
                self.context.root / "references",
                self.context.root / "tests",
            ):
                scan_tree(
                    historical_root,
                    "historical_index",
                    "repo-history",
                    "historical index or generated snapshot can preserve the target",
                )
            for repo_ref_root in (
                self.context.root / "scripts",
                self.context.root / "config",
                self.context.root / "references",
                self.context.root / "tests",
                self.context.root / "agents",
                self.context.root / ".idea",
                self.context.root / ".vscode",
            ):
                scan_tree(
                    repo_ref_root,
                    "repo_reference",
                    "repo-reference",
                    "repo scripts, configs, or skill docs can reintroduce the target",
                )
            scan_text_paths(
                [
                    self.context.root / "SKILL.md",
                    self.context.root / "README.md",
                    self.context.root / "agents" / "openai.yaml",
                    self.context.root / "references" / "README.md",
                ],
                "repo_reference",
                "repo-reference",
                "repo docs or route config can reintroduce the target",
            )

        layer_counts: dict[str, int] = {}
        for finding in findings:
            layer_counts[finding.source_layer] = layer_counts.get(finding.source_layer, 0) + 1

        public_roots = report_public_roots(self.context)
        public_findings = [
            TraceFinding(
                source_layer=finding.source_layer,
                source=finding.source,
                path=public_display_path(Path(finding.path), home=self.context.home, root=self.context.root, public_roots=public_roots),
                matched=public_text(finding.matched, home=self.context.home, root=self.context.root, public_roots=public_roots),
                evidence=public_text(finding.evidence, home=self.context.home, root=self.context.root, public_roots=public_roots),
                reason=finding.reason,
                target_id=finding.target_id,
            )
            for finding in findings
        ]
        summary = {
            "finding_count": len(findings),
            "layer_counts": dict(sorted(layer_counts.items())),
            "matched_needles": [
                public_text(needle, home=self.context.home, root=self.context.root, public_roots=public_roots)
                for needle in needles
            ],
        }
        return TraceReport(
            created_at=now_iso(),
            mode="trace",
            home=public_display_path(self.context.home, home=self.context.home, root=self.context.root, public_roots=public_roots),
            root=public_display_path(self.context.root, home=self.context.home, root=self.context.root, public_roots=public_roots),
            target_path=public_display_path(resolved_target, home=self.context.home, root=self.context.root, public_roots=public_roots),
            keyword=keyword,
            findings=public_findings,
            summary=summary,
        )


    def discover_targets(self) -> list[CleanupTarget]:
        from .policy import discover_targets as _discover_targets

        return _discover_targets(self)


    def _discover_targets_impl(self) -> list[CleanupTarget]:
        self._validate_runtime_context()
        targets: list[CleanupTarget] = []
        targets.extend(self._discover_base_targets())
        targets.extend(self._discover_hidden_home_targets())
        targets.extend(self._discover_system_targets())
        targets.extend(self._discover_flutter_targets())
        targets.extend(self._discover_app_leftovers_targets())
        return targets


    def _target_factory(self):
        home = self.context.home
        keep_days = self.context.days_to_keep
        from .policy import resolve_target_protection, resolve_target_rollback

        def make(
            target_id: str,
            name: str,
            category: str,
            kind: str,
            raw_paths: Iterable[str | Path],
            *,
            risk: str = "low",
            recoverable: bool = True,
            requires_confirmation: bool = False,
            required_tools: tuple[str, ...] = (),
            command: tuple[str, ...] = (),
            dry_run_command: tuple[str, ...] = (),
            cwd: Path | None = None,
            min_age_days: int = keep_days,
            source_layer: str = "runtime_artifact",
            protection: str = "",
            rollback_strategy: str = "",
            validation_patterns: tuple[str, ...] = (),
            metadata: dict[str, Any] | None = None,
        ) -> CleanupTarget:
            paths = expand_patterns(raw_paths, home)
            effective_metadata = metadata or {}
            effective_protection = resolve_target_protection(protection, effective_metadata, requires_confirmation)
            effective_rollback = resolve_target_rollback(rollback_strategy, kind)
            return CleanupTarget(
                target_id=target_id,
                name=name,
                category=category,
                kind=kind,
                paths=paths,
                risk=risk,
                recoverable=recoverable,
                requires_confirmation=requires_confirmation,
                required_tools=required_tools,
                command=command,
                dry_run_command=dry_run_command,
                cwd=cwd,
                min_age_days=min_age_days,
                source_layer=_validated_choice(source_layer, SOURCE_LAYERS, "runtime_artifact"),
                protection=_validated_choice(effective_protection, PROTECTIONS, "normal"),
                rollback_strategy=_validated_choice(effective_rollback, ROLLBACK_STRATEGIES, "none"),
                validation_patterns=validation_patterns,
                metadata=effective_metadata,
            )

        return make


    def _discover_base_targets(self) -> list[CleanupTarget]:
        home = self.context.home
        make = self._target_factory()
        return [
            # 缓存**每天都被重写**：按 7 天保留期筛，实测本机 1.38 GB 里**可清 0 字节**
            # （13,000+ 个文件全部在 7 天内），等于这个目标形同虚设。1 天足够避开"正在写"的文件。
            make(
                "home-caches", "用户缓存", "cache", "purge_tree",
                [home / "Library" / "Caches"], min_age_days=1,
            ),
            make("home-logs", "Home logs", "logs", "purge_tree", [home / "Library" / "Logs"]),
            make("xcode-derived-data", "Xcode DerivedData", "xcode", "purge_tree", [home / "Library" / "Developer" / "Xcode" / "DerivedData"]),
            make("xcode-archives", "Xcode Archives", "xcode", "purge_tree", [home / "Library" / "Developer" / "Xcode" / "Archives"]),
            make("xcode-device-support", "Xcode Device Support", "xcode", "purge_tree", [home / "Library" / "Developer" / "Xcode" / "iOS DeviceSupport"]),
            make(
                "simctl-delete-unavailable",
                "CoreSimulator devices",
                "xcode",
                "command",
                [home / "Library" / "Developer" / "CoreSimulator" / "Devices"],
                required_tools=("xcrun",),
                command=("xcrun", "simctl", "delete", "unavailable"),
                dry_run_command=("xcrun", "simctl", "list", "devices"),
                metadata={"timeout": 180, "command_label": "xcrun simctl delete unavailable"},
            ),
            make("playwright-cache", "Playwright cache", "browser-cache", "purge_tree", [home / "Library" / "Caches" / "ms-playwright"]),
            make("npm-cache", "npm cache", "package-cache", "purge_tree", [home / ".npm" / "_cacache"]),
            make("pnpm-store", "pnpm store", "package-cache", "purge_tree", [home / ".pnpm-store"]),
            make("pip-cache", "pip cache", "package-cache", "purge_tree", [home / "Library" / "Caches" / "pip"]),
            make("gradle-cache", "Gradle cache", "android", "purge_tree", [home / ".gradle" / "caches", home / ".gradle" / "daemon"]),
            make("cocoapods-cache", "CocoaPods cache", "ios", "purge_tree", [home / ".cocoapods" / "repos", home / "Library" / "Caches" / "CocoaPods"]),
            make(
                "vscode-cache",
                "VS Code cache",
                "ide",
                "purge_tree",
                [
                    home / "Library" / "Application Support" / "Code" / "Cache",
                    home / "Library" / "Application Support" / "Code" / "CachedData",
                    home / "Library" / "Application Support" / "Code" / "User" / "workspaceStorage",
                ],
            ),
            make("jetbrains-cache", "JetBrains cache", "ide", "purge_tree", [home / "Library" / "Caches" / "JetBrains"]),
            # 2026-10-19 合并：原来的 `homebrew-cache`（直接删 ~/Library/Caches/Homebrew 目录）
            # 与 `brew-cleanup`（跑 brew cleanup）指向同一处，同时勾选会做两遍。按用户决定
            # 只保留 `brew-cleanup`：交给 Homebrew 自己的清理逻辑，比我们硬删目录更稳。
            make(
                "brew-cleanup",
                "Homebrew cleanup",
                "homebrew",
                "command",
                [home / "Library" / "Caches" / "Homebrew"],
                required_tools=("brew",),
                command=("brew", "cleanup", "--prune", str(self.context.days_to_keep)),
                dry_run_command=("brew", "cleanup", "--dry-run", "--prune", str(self.context.days_to_keep)),
                # brew 在大缓存上可能跑几分钟，但不该无限等。
                metadata={"command_label": "brew cleanup", "timeout": 300},
            ),
            make(
                "docker-prune",
                "Docker prune",
                "docker",
                "command",
                [home / "Library" / "Containers" / "com.docker.docker", home / "Library" / "Group Containers" / "group.com.docker"],
                risk="high",
                recoverable=False,
                requires_confirmation=True,
                required_tools=("docker",),
                command=("docker", "system", "prune", "-f"),
                dry_run_command=("docker", "system", "df"),
                metadata={"command_label": "docker system prune -f", "timeout": 600},
            ),
            make(
                "trash",
                "Trash",
                "user-files",
                "trash_tree",
                [home / ".Trash"],
                risk="medium",
                requires_confirmation=True,
                source_layer="user_data",
                rollback_strategy="trash",
                validation_patterns=("~/.Trash",),
            ),
            make(
                "browser-caches",
                "浏览器缓存",
                "browser",
                "purge_tree",
                [
                    home / "Library" / "Caches" / "Firefox",
                    home / "Library" / "Caches" / "Google" / "Chrome",
                    home / "Library" / "Caches" / "com.apple.Safari",
                ],
                risk="low",
                # 浏览器缓存**每天都重写**：按 7 天保留期筛会永远是 0（本机实测 10,417 个文件
                # 全部在 7 天内）。缓存删了会自动重建，所以整目录搬走、不看保留期。
                min_age_days=0,
                source_layer="runtime_artifact",
                metadata={
                    "label": "浏览器缓存（不含 Cookies / 登录数据）",
                    "move_whole_paths": True,
                },
            ),
            make(
                "installers",
                "安装包（.dmg / .pkg）",
                "user-files",
                "trash_glob",
                [home / "Downloads"],
                risk="high",
                requires_confirmation=True,
                source_layer="user_data",
                min_age_days=max(self.context.days_to_keep, 30),
                rollback_strategy="trash",
                metadata={
                    "patterns": ["*.dmg", "*.pkg", "*.iso"],
                    "label": "Downloads 里的安装包",
                },
            ),
            make(
                "ios-backups",
                "iOS 备份",
                "user-files",
                "trash_glob",
                [home / "Library" / "Application Support" / "MobileSync" / "Backup"],
                risk="high",
                requires_confirmation=True,
                source_layer="user_data",
                min_age_days=max(self.context.days_to_keep, 30),
                rollback_strategy="trash",
                metadata={
                    "patterns": ["*"],
                    "children_only": True,
                    "label": "每个子目录是一份 iPhone/iPad 备份",
                },
            ),
            make(
                "downloads",
                "Downloads",
                "user-files",
                "trash_tree",
                [home / "Downloads"],
                risk="high",
                requires_confirmation=True,
                source_layer="user_data",
                rollback_strategy="trash",
                validation_patterns=("~/Downloads",),
            ),
            make(
                "flutter-cleanup-root",
                "Flutter cache cleanup",
                "flutter",
                "command",
                [],
                required_tools=("flutter",),
                command=("flutter", "clean"),
                dry_run_command=("flutter", "--version"),
                metadata={"command_label": "flutter clean"},
            ),
        ]


    def _discover_hidden_home_targets(self) -> list[CleanupTarget]:
        if not self.context.include_hidden_home:
            return []
        home = self.context.home
        make = self._target_factory()
        targets = [
            make(
                "home-dot-git",
                "Home directory git metadata",
                "hidden-home",
                "trash_tree",
                [home / ".git"],
                risk="high",
                requires_confirmation=True,
                source_layer="repo_reference",
                protection="approved_plan",
                rollback_strategy="trash",
                validation_patterns=(".git",),
                metadata={"cleanup_requires_approved_plan": True, "move_whole_paths": True},
            ),
            make(
                "home-npm-cache",
                "Home npm cache",
                "hidden-home",
                "purge_tree",
                [home / ".npm" / "_cacache", home / ".npm" / "_npx"],
                risk="low",
                metadata={"cleanup_requires_approved_plan": True},
            ),
            make(
                "home-precommit-cache",
                "Home pre-commit cache",
                "hidden-home",
                "purge_tree",
                [home / ".cache" / "pre-commit"],
                risk="low",
                metadata={"cleanup_requires_approved_plan": True},
            ),
        ]
        for child in sorted(home.iterdir(), key=lambda item: item.name.lower()):
            if not child.name.startswith(".") or child.name in {".", "..", ".Trash"}:
                continue
            if child in {home / ".git", home / ".npm", home / ".cache"}:
                continue
            if child.name in {".ssh", ".config"}:
                continue
            target_id = f"hidden-home:{child.name.lstrip('.') or 'dot'}"
            metadata = {
                "cleanup_requires_approved_plan": True,
                "hidden_home_path": str(child),
                "move_whole_paths": True,
            }
            targets.append(
                make(
                    target_id,
                    f"Hidden home item ({child.name})",
                    "hidden-home",
                    "trash_tree",
                    [child],
                    risk="high",
                    requires_confirmation=True,
                    source_layer="user_data",
                    protection="approved_plan",
                    rollback_strategy="trash",
                    validation_patterns=(child.name,),
                    metadata=metadata,
                )
            )
        return targets


    def _discover_system_targets(self) -> list[CleanupTarget]:
        if not self.context.include_system or len(self.context.system_roots) < 4:
            return []
        make = self._target_factory()
        return [
            make(
                "system-caches",
                "System caches",
                "system",
                "purge_tree",
                [self.context.system_roots[0]],
                risk="high",
                recoverable=False,
                requires_confirmation=True,
                protection="approved_plan",
            ),
            make(
                "system-logs",
                "System logs",
                "system",
                "purge_tree",
                [self.context.system_roots[1]],
                risk="high",
                recoverable=False,
                requires_confirmation=True,
                protection="approved_plan",
            ),
            make(
                "system-tmp",
                "System temp",
                "system",
                "purge_tree",
                [self.context.system_roots[2], self.context.system_roots[3]],
                risk="high",
                recoverable=False,
                requires_confirmation=True,
                protection="approved_plan",
            ),
        ]



    def _walk_pubspecs(self, root: Path, pruned_names: set[str]) -> list[Path]:
        """找出 `pubspec.yaml`，**剪掉**依赖目录与 `~/Library`。

        为什么要剪：全盘遍历一个真实主目录要十几秒，其中绝大部分在 `node_modules`、`.git`、
        `~/Library/Containers` 里——那些地方不可能有值得清理的 Flutter 工程。
        顺序需保持稳定（原来靠 `sorted`），所以这里收集后统一排序。
        """
        found: list[Path] = []
        for current, dirs, files in os.walk(root, onerror=lambda _exc: None):
            here = Path(current)
            depth = len(here.relative_to(root).parts)
            if depth >= self.FLUTTER_MAX_DEPTH:
                dirs[:] = []                # 太深了：不再往下走（工程根不会埋在这么深）
            if here == root and "Library" in dirs:
                dirs.remove("Library")      # 家目录下的 Library 整体跳过
            dirs[:] = sorted(d for d in dirs if d not in pruned_names and not d.startswith("."))
            if "pubspec.yaml" in files:
                found.append(here / "pubspec.yaml")
        return sorted(found)


    # 常见工程目录：只在这些地方找 Flutter 工程。
    # 理由（2026-10-19 实测）：为找 `pubspec.yaml` 遍历整个家目录要走 **9 万多个目录、10.7 秒**，
    # 而 Flutter 工程几乎不会散落在任意角落。需要覆盖别处时设 `flutter_search_root` 即可。
    FLUTTER_SEARCH_CANDIDATES = (
        "~/Workspace",
        "~/Projects",
        "~/Developer",
        "~/code",
        "~/src",
        "~/Documents",
        "~/Desktop",
    )

    FLUTTER_MAX_DEPTH = 6


    def _flutter_roots(self) -> list[Path]:
        configured = self.context.flutter_search_root
        if configured:
            return [configured] if Path(configured).exists() else []
        roots = []
        for raw in self.FLUTTER_SEARCH_CANDIDATES:
            candidate = Path(os.path.expanduser(raw))
            if candidate.is_dir():
                roots.append(candidate)
        return roots


    def _discover_flutter_targets(self) -> list[CleanupTarget]:
        roots = self._flutter_roots()
        if not roots:
            return []

        make = self._target_factory()
        targets: list[CleanupTarget] = []
        seen: set[str] = set()
        # 2026-10-19：原来用 `root.rglob("pubspec.yaml")` 遍历**整个主目录**，`.git`/`node_modules`
        # 还是走完之后才过滤（已经白走了）。实测这是全盘扫描的大头（26s 里绝大部分），
        # 而且会在 `~/Library/Containers/...` 里被信号打断抛 `InterruptedError` 直接崩掉。
        # 改成带剪枝的遍历：不进入依赖目录、不进 `~/Library`，并忽略取不到的目录。
        pruned_names = {".git", "node_modules", "Pods", ".dart_tool", "build", ".Trash"}
        pubspecs: list[Path] = []
        for root in roots:
            pubspecs.extend(self._walk_pubspecs(root, pruned_names))
        for pubspec in sorted(pubspecs):
            project_root = pubspec.parent
            target_id = f"flutter-cleanup:{project_root.name}"
            if target_id in seen:
                continue
            seen.add(target_id)
            paths = (
                project_root / "build",
                project_root / ".dart_tool",
                project_root / ".packages",
                project_root / "pubspec.lock",
                project_root / ".fvm",
                project_root / ".fvmrc",
                project_root / "android" / "build",
                project_root / "android" / ".gradle",
                project_root / "android" / "app" / "build",
                project_root / "ios" / "Pods",
                project_root / "ios" / "Podfile.lock",
                project_root / "ios" / ".symlinks",
                project_root / "ios" / "Flutter" / "Flutter.framework",
                project_root / "ios" / "Flutter" / "Flutter.podspec",
            )
            targets.append(
                make(
                    target_id,
                    f"Flutter cleanup ({project_root.name})",
                    "flutter",
                    "flutter_project",
                    paths,
                    risk="low",
                    recoverable=True,
                    requires_confirmation=False,
                    required_tools=("flutter",),
                    command=("flutter", "clean"),
                    dry_run_command=("flutter", "--version"),
                    cwd=project_root,
                    min_age_days=self.context.days_to_keep,
                    metadata={"project_root": str(project_root)},
                )
            )
        return targets


    def _discover_app_leftovers_targets(self) -> list[CleanupTarget]:
        app_path = self.context.app_path
        if not app_path:
            return []
        app_path = app_path.resolve()
        bundle_id = _read_bundle_id(app_path)
        app_name = app_path.stem.removesuffix(".app") or app_path.stem
        needles = [app_name, bundle_id] if bundle_id else [app_name]
        search_roots = [
            self.context.home / "Library" / "Application Scripts",
            self.context.home / "Library" / "Application Support",
            self.context.home / "Library" / "Containers",
            self.context.home / "Library" / "Group Containers",
            self.context.home / "Library" / "Caches",
            self.context.home / "Library" / "HTTPStorages",
            self.context.home / "Library" / "Preferences",
            self.context.home / "Library" / "Preferences" / "ByHost",
            self.context.home / "Library" / "Saved Application State",
            self.context.home / "Library" / "WebKit",
            *self.context.system_roots,
        ]

        matches: list[Path] = [app_path]
        for root in search_roots:
            if not root.exists():
                continue
            if root.name == "receipts":
                try:
                    for entry in root.iterdir():
                        if _matches_name(entry.name, needles):
                            matches.append(entry.resolve())
                except PermissionError:
                    continue
                continue
            matches.extend(_find_matching_children(root, needles))

        unique_matches: list[Path] = []
        seen: set[str] = set()
        for path in matches:
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            unique_matches.append(path)

        if len(unique_matches) <= 1:
            return []

        make = self._target_factory()
        return [
            make(
                f"app-leftovers:{app_name}",
                f"App leftovers ({app_name})",
                "app-leftovers",
                "trash_tree",
                unique_matches,
                risk="high",
                recoverable=True,
                requires_confirmation=True,
                source_layer="runtime_artifact",
                protection="approved_plan",
                rollback_strategy="trash",
                validation_patterns=(app_name, bundle_id) if bundle_id else (app_name,),
                metadata={
                    "bundle_id": bundle_id,
                    "app_name": app_name,
                    "move_whole_paths": True,
                },
            )
        ]


    def scan_targets(self, targets: Sequence[CleanupTarget]) -> list[TargetScan]:
        out: list[TargetScan] = []
        owner_uid = os.getuid()
        for target in targets:
            cutoff_ts = time.time() - _effective_cutoff_seconds(target, days_to_keep=self.context.days_to_keep)
            cached = self.cache.get(target.target_id)
            if cached is not None:
                out.append(cached)
                continue
            existing_paths: list[str] = []
            missing_paths: list[str] = []
            total_bytes = 0
            eligible_bytes = 0
            total_files = 0
            eligible_files = 0
            newest_mtime: float | None = None
            oldest_mtime: float | None = None
            exists = False

            for path in target.paths:
                if not path.exists():
                    missing_paths.append(str(path))
                    continue
                exists = True
                existing_paths.append(str(path))
                if target.kind == "trash_glob":
                    patterns = tuple(target.metadata.get("patterns") or ())
                    stats = _glob_stats(
                        [path], patterns, cutoff_ts,
                        children_only=bool(target.metadata.get("children_only")),
                    )
                elif self.context.parallel_scan and path.is_dir():
                    stats = tree_stats_parallel(
                        path,
                        cutoff_ts=cutoff_ts if target.kind != "command" else None,
                        max_workers=self.context.scan_workers,
                    )
                else:
                    stats = tree_stats(path, cutoff_ts=cutoff_ts if target.kind != "command" else None)
                total_bytes += int(stats["total_bytes"])
                eligible_bytes += int(stats["eligible_bytes"])
                total_files += int(stats["total_files"])
                eligible_files += int(stats["eligible_files"])
                if stats["newest_mtime"] is not None:
                    newest_mtime = float(stats["newest_mtime"]) if newest_mtime is None else max(newest_mtime, float(stats["newest_mtime"]))
                if stats["oldest_mtime"] is not None:
                    oldest_mtime = float(stats["oldest_mtime"]) if oldest_mtime is None else min(oldest_mtime, float(stats["oldest_mtime"]))

            notes: list[str] = []
            for path in target.paths:
                if not path.exists():
                    continue
                notes.extend(self._collect_target_notes(target, path, total_bytes, owner_uid))

            scan = TargetScan(
                target=target,
                exists=exists,
                total_bytes=total_bytes,
                eligible_bytes=(
                    total_bytes
                    if target.kind == "command" or target.metadata.get("move_whole_paths")
                    else eligible_bytes
                ),
                total_files=total_files,
                eligible_files=(
                    total_files
                    if target.kind == "command" or target.metadata.get("move_whole_paths")
                    else eligible_files
                ),
                newest_mtime=newest_mtime,
                oldest_mtime=oldest_mtime,
                existing_paths=tuple(existing_paths),
                missing_paths=tuple(missing_paths),
                notes=tuple(notes),
            )
            self.cache.store(scan)
            out.append(scan)
        return out


    def plan_targets(self, scans: Sequence[TargetScan]) -> list[PlanItem]:
        from .policy import plan_targets as _plan_targets

        return _plan_targets(self, scans)


    def _plan_targets_impl(self, scans: Sequence[TargetScan]) -> list[PlanItem]:
        from .policy import evaluate_plan_item

        return [evaluate_plan_item(self, scan) for scan in scans]


    def _evaluate_plan_item_impl(self, scan: TargetScan) -> PlanItem:
        from .policy import decide_plan_item

        probe_facts = self._probe_target_facts(scan.target)
        return decide_plan_item(
            self.context,
            scan,
            missing_tools=probe_facts.missing_tools,
            docker_context_local=probe_facts.docker_context_local if probe_facts.docker_context_local is not None else True,
        )


    def _probe_target_facts(self, target: CleanupTarget) -> ProbeFacts:
        missing_tools = tuple(tool for tool in target.required_tools if self.runner.which(tool) is None)
        docker_context_local: bool | None = None
        if target.target_id == "docker-prune":
            docker_context_local = self._docker_context_is_local()
        return ProbeFacts(
            missing_tools=missing_tools,
            docker_context_local=docker_context_local,
        )


    def _collect_target_notes(
        self,
        target: CleanupTarget,
        path: Path,
        total_bytes: int,
        owner_uid: int,
    ) -> list[str]:
        notes: list[str] = []
        notes.extend(self._protected_session_notes(path))
        notes.extend(self._allocated_bytes_notes(path, total_bytes))
        notes.extend(self._git_home_notes(path))
        notes.extend(self._container_bundle_notes(path))
        notes.extend(self._non_owner_cache_notes(path, owner_uid))
        return notes


    def _protected_session_notes(self, path: Path) -> list[str]:
        protected = _first_protected_session_path(path)
        if not protected:
            return []
        protected_path, protected_reason = protected
        return [
            f"protected_session={protected_reason}",
            f"protected_path={protected_path}",
        ]


    def _allocated_bytes_notes(self, path: Path, total_bytes: int) -> list[str]:
        if path.name != "Docker.raw":
            return []
        allocated = _allocated_bytes(path)
        if allocated and allocated != total_bytes:
            return [f"allocated_bytes={allocated}"]
        return []


    def _git_home_notes(self, path: Path) -> list[str]:
        if path.name == ".git" and path.resolve() == (self.context.home / ".git").resolve():
            return ["home directory appears to be a git worktree root"]
        return []


    def _container_bundle_notes(self, path: Path) -> list[str]:
        if "Containers" not in path.parts or path.parent.name != "Containers":
            return []
        bundle_id = _read_container_bundle_id(path)
        if bundle_id:
            return [f"container_bundle_id={bundle_id}"]
        return []


    def _non_owner_cache_notes(self, path: Path, owner_uid: int) -> list[str]:
        if "_cacache" not in path.parts:
            return []
        non_owner_paths = _find_non_owner_paths(path, owner_uid)
        if not non_owner_paths:
            return []
        notes = [f"non_owner_entries={len(non_owner_paths)}"]
        notes.extend(f"non_owner_path={item}" for item in non_owner_paths[:3])
        return notes


    def _docker_context_is_local(self) -> bool:
        if self.runner.which("docker") is None:
            return False
        show = self.runner.run(["docker", "context", "show"])
        if show.returncode != 0:
            return False
        context_name = (show.stdout or "").strip()
        if not context_name:
            return False
        inspect = self.runner.run(["docker", "context", "inspect", context_name, "--format", "{{.Endpoints.docker.Host}}"])
        if inspect.returncode != 0:
            return False
        host = (inspect.stdout or "").strip()
        return host.startswith("unix://") or host.startswith("npipe://")


    def _public_roots(self) -> tuple[Path, ...]:
        return report_public_roots(self.context)


    def _public_path(self, path: str | Path) -> str:
        return public_display_path(Path(path), home=self.context.home, root=self.context.root, public_roots=self._public_roots())


    def _public_text(self, text: str) -> str:
        return public_text(text, home=self.context.home, root=self.context.root, public_roots=self._public_roots())


    def _public_note(self, note: str) -> str:
        return public_note(note, home=self.context.home, root=self.context.root, public_roots=self._public_roots())


    def _public_plan_items(self, plan_items: Sequence[PlanItem]) -> list[PlanItem]:
        return [
            PlanItem(
                target_id=item.target_id,
                name=item.name,
                category=item.category,
                kind=item.kind,
                risk=item.risk,
                status=item.status,
                reason=self._public_note(item.reason),
                estimated_bytes=item.estimated_bytes,
                actual_bytes=item.actual_bytes,
                paths=tuple(self._public_path(path) for path in item.paths),
                command_output=self._public_text(item.command_output) if item.command_output else "",
                requires_confirmation=item.requires_confirmation,
                recoverable=item.recoverable,
                scope_status=item.scope_status,
                source_layer=item.source_layer,
                protection=item.protection,
                rollback_strategy=item.rollback_strategy,
                validation_patterns=item.validation_patterns,
            )
            for item in plan_items
        ]


    def _public_backup_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        if not manifest:
            return {}
        public = dict(manifest)
        def redact_path(value: str) -> str:
            if value.startswith(("~", "<root>", "<external>")):
                return value
            return self._public_path(value)
        for key in ("backup_dir", "touched_manifest", "sha256_manifest", "manifest_json"):
            if public.get(key):
                public[key] = redact_path(str(public[key]))
        if public.get("paths"):
            public["paths"] = [redact_path(str(path)) for path in public["paths"]]
        return public


    def _public_residual_validation(self, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in rows:
            public = dict(row)
            public["sample_hits"] = [self._public_text(str(hit)) for hit in row.get("sample_hits", [])]
            out.append(public)
        return out


    def _build_top_consumers(self, scans: Sequence[TargetScan]) -> list[dict[str, Any]]:
        ordered = sorted(scans, key=lambda scan: (scan.eligible_bytes, scan.total_bytes), reverse=True)
        out: list[dict[str, Any]] = []
        for scan in ordered:
            out.append(
                {
                    "target_id": scan.target.target_id,
                    "name": scan.target.name,
                    "category": scan.target.category,
                    "kind": scan.target.kind,
                    "risk": scan.target.risk,
                    "source_layer": scan.target.source_layer,
                    "protection": scan.target.protection,
                    "rollback_strategy": scan.target.rollback_strategy,
                    "validation_patterns": list(scan.target.validation_patterns),
                    "status": "missing" if not scan.exists else "present",
                    "total_bytes": scan.total_bytes,
                    "eligible_bytes": scan.eligible_bytes,
                    "paths": [self._public_path(path) for path in scan.existing_paths],
                    "notes": [self._public_note(note) for note in scan.notes],
                }
            )
        return out


    def _make_report(
        self,
        *,
        mode: str,
        before_scans: Sequence[TargetScan],
        after_scans: Sequence[TargetScan],
        plan_items: list[PlanItem],
        actual_reclaimed_bytes: int,
        before_free_bytes: int,
        after_free_bytes: int,
        notes: list[str],
        backup_manifest: dict[str, Any] | None = None,
        residual_validation: list[dict[str, Any]] | None = None,
    ) -> StorageReport:
        before_total_bytes = sum(scan.total_bytes for scan in before_scans)
        after_total_bytes = sum(scan.total_bytes for scan in after_scans)
        estimated_reclaimed_bytes = sum(item.estimated_bytes for item in plan_items if item.status in {"planned", "ready", "cleaned"})
        return StorageReport(
            created_at=now_iso(),
            mode=mode,
            home=self._public_path(self.context.home),
            root=self._public_path(self.context.root),
            days_to_keep=self.context.days_to_keep,
            dry_run=self.context.dry_run or not self.context.apply,
            apply_requested=self.context.apply,
            before_free_bytes=before_free_bytes,
            after_free_bytes=after_free_bytes,
            before_total_bytes=before_total_bytes,
            after_total_bytes=after_total_bytes,
            estimated_reclaimed_bytes=estimated_reclaimed_bytes,
            actual_reclaimed_bytes=actual_reclaimed_bytes,
            top_consumers=self._build_top_consumers(after_scans if mode == "clean" else before_scans),
            plan_items=self._public_plan_items(plan_items),
            notes=[self._public_note(note) for note in notes],
            approved_targets=tuple(sorted(self.context.approved_targets)),
            backup_manifest=self._public_backup_manifest(backup_manifest or {}),
            residual_validation=self._public_residual_validation(residual_validation or []),
        )


    def audit(self) -> StorageReport:
        sig = self.cache.signature(self.context, mode="audit")
        if self.context.use_cache and not self.context.cache_refresh:
            cached = self.cache.load_report(sig)
            if cached is not None:
                return StorageReport.from_dict(cached)

        from .policy import discover_targets

        targets = discover_targets(self)
        before_scans = self.scan_targets(targets)
        from .policy import plan_targets

        plan_items = plan_targets(self, before_scans)
        free_bytes = shutil.disk_usage(self.context.root).free
        report = self._make_report(
            mode="audit",
            before_scans=before_scans,
            after_scans=before_scans,
            plan_items=plan_items,
            actual_reclaimed_bytes=0,
            before_free_bytes=free_bytes,
            after_free_bytes=free_bytes,
            notes=self._collect_notes(plan_items, before_scans),
            backup_manifest={},
            residual_validation=[],
        )
        if self.context.use_cache:
            self.cache.save_report(sig, report.to_dict())
        return report


    def plan(self) -> StorageReport:
        sig = self.cache.signature(self.context, mode="plan")
        if self.context.use_cache and not self.context.cache_refresh:
            cached = self.cache.load_report(sig)
            if cached is not None:
                return StorageReport.from_dict(cached)

        from .policy import discover_targets

        targets = discover_targets(self)
        before_scans = self.scan_targets(targets)
        from .policy import plan_targets

        plan_items = plan_targets(self, before_scans)
        free_bytes = shutil.disk_usage(self.context.root).free
        report = self._make_report(
            mode="plan",
            before_scans=before_scans,
            after_scans=before_scans,
            plan_items=plan_items,
            actual_reclaimed_bytes=0,
            before_free_bytes=free_bytes,
            after_free_bytes=free_bytes,
            notes=self._collect_notes(plan_items, before_scans),
            backup_manifest={},
            residual_validation=[],
        )
        if self.context.use_cache:
            self.cache.save_report(sig, report.to_dict())
        return report


    def _collect_notes(self, plan_items: Sequence[PlanItem], scans: Sequence[TargetScan]) -> list[str]:
        notes: list[str] = []
        if self.context.approved_targets:
            notes.append(f"approved targets: {', '.join(sorted(self.context.approved_targets))}")
        notes.append("cleanup rule: list exact targets first, confirm, then clean only within approved scope")
        for item in plan_items:
            if item.status == "skipped":
                notes.append(f"{item.target_id}: {item.reason}")
            elif item.status == "blocked":
                notes.append(f"{item.target_id}: {item.reason}")
            elif item.status == "failed":
                notes.append(f"{item.target_id}: {item.reason}")
        for scan in scans:
            if not scan.exists:
                notes.append(f"{scan.target.target_id}: target path missing")
        return notes
