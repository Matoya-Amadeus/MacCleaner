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
    COMMAND_TIMEOUT_SECONDS, core_symbol, CleanupTarget, CommandRunner, CommandTimeoutResult, DEFAULT_PUBLIC_ROOTS, DEFAULT_SYSTEM_ROOTS, ExplicitPlanRequiredError, HIGH_RISK_VALUES, MAX_HASH_BYTES, PROFILES, PROTECTIONS, PlanItem, ProbeFacts, ROLLBACK_STRATEGIES, SMALL_TEXT_BACKUP_BYTES, SOURCE_LAYERS, ScanCache, StorageContext, StorageReport, TEXT_BACKUP_SUFFIXES, TRACE_MAX_FILE_BYTES, TRACE_SKIP_DIRS, TRACE_TEXT_SUFFIXES, TargetScan, TraceFinding, TraceReport, _access_blocker, _accounted_size, _allocated_bytes, _cleanup_tree, _compact_trace_text, _denied_reason, _effective_cutoff_seconds, _find_matching_children, _find_non_owner_paths, _first_protected_session_path, _glob_matches, _glob_stats, _is_probably_text_file, _is_relative_to, _iter_trace_files, _match_text, _matches_name, _normalize_trace_text, _protected_session_reason, _read_bundle_id, _read_container_bundle_id, _read_match, _safe_relpath, _sha256_for_file, _shallow_children, _trace_needles, _validate_materialized_output_path, _validated_choice, cleanup_stamp, command_env, expand_path, expand_patterns, file_older_than, human_bytes, move_to_trash, now_iso, plan_item_to_dict, public_display_path, public_note, public_text, remove_path, report_public_roots, tree_stats, unique_trash_path, walk_files,
)


def _command_timeout() -> float:
    """动态读取 core.COMMAND_TIMEOUT_SECONDS。

    测试会 monkeypatch ``maccleaner.core.COMMAND_TIMEOUT_SECONDS`` 来模拟超时，
    所以这里不能直接用 ``from .core_models import COMMAND_TIMEOUT_SECONDS`` 的值绑定
    （拆分后该常量定义在 core_models，但在 core 重新导出）。
    """
    return core_symbol("COMMAND_TIMEOUT_SECONDS")


class CleanupMixin:

    def _default_receipt_dir(self) -> Path:
        state_root = self.context.state_root or (self.context.home / ".mac-storage-manager")
        return self.context.receipt_dir or (state_root / "receipts")


    def _default_backup_dir(self) -> Path:
        state_root = self.context.state_root or (self.context.home / ".mac-storage-manager")
        return self.context.backup_dir or (state_root / "backups" / f"backup-{cleanup_stamp()}")


    def _should_back_up(self, target: CleanupTarget) -> bool:
        from .policy import should_back_up_target

        return should_back_up_target(target)


    def _iter_backup_sources(self, path: Path) -> Iterable[Path]:
        if not path.exists():
            return []
        if path.is_file() or path.is_symlink():
            return [path]
        files: list[Path] = []
        for current, _st in walk_files(path):
            files.append(current)
        return files


    def _build_backup_manifest(self, scans: Sequence[TargetScan], plan_items: Sequence[PlanItem]) -> dict[str, Any]:
        if self.context.dry_run or not self.context.apply:
            return {"enabled": False, "backup_dir": "", "candidate_count": 0, "copied_count": 0, "paths": []}
        targets_by_id = {item.target_id: item for item in plan_items}
        candidate_scans = [
            scan
            for scan in scans
            if targets_by_id.get(scan.target.target_id) and targets_by_id[scan.target.target_id].status in {"ready", "planned"}
            and self._should_back_up(scan.target)
        ]
        if not candidate_scans:
            return {"enabled": False, "backup_dir": "", "candidate_count": 0, "copied_count": 0, "paths": []}

        backup_dir = self._default_backup_dir().resolve()
        backup_dir.mkdir(parents=True, exist_ok=True)
        touched_lines: list[str] = []
        sha_lines: list[str] = []
        copied_files: list[str] = []
        hashed_files = 0
        for scan in candidate_scans:
            for rel_path in scan.existing_paths:
                source = Path(rel_path)
                if not source.exists():
                    continue
                for item in self._iter_backup_sources(source):
                    try:
                        stat_result = item.stat()
                    except Exception:
                        continue
                    rel = _safe_relpath(item, (self.context.home, self.context.root))
                    touched_lines.append(rel)
                    if stat_result.st_size <= MAX_HASH_BYTES:
                        try:
                            digest = _sha256_for_file(item)
                        except Exception:
                            digest = "sha256-error"
                    else:
                        digest = "sha256-skipped-large-file"
                    sha_lines.append(f"{digest}  {rel}")
                    hashed_files += 1
                    if stat_result.st_size <= SMALL_TEXT_BACKUP_BYTES and _is_probably_text_file(item):
                        destination = backup_dir / rel
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, destination)
                        copied_files.append(str(destination))

        touched_manifest = backup_dir / "touched-files.txt"
        sha_manifest = backup_dir / "sha256.txt"
        metadata_path = backup_dir / "manifest.json"
        touched_manifest.write_text("\n".join(touched_lines) + ("\n" if touched_lines else ""), encoding="utf-8")
        sha_manifest.write_text("\n".join(sha_lines) + ("\n" if sha_lines else ""), encoding="utf-8")
        manifest = {
            "enabled": True,
            "backup_dir": str(backup_dir),
            "candidate_count": len(candidate_scans),
            "copied_count": len(copied_files),
            "hashed_count": hashed_files,
            "touched_manifest": str(touched_manifest),
            "sha256_manifest": str(sha_manifest),
            "paths": copied_files,
            "targets": [scan.target.target_id for scan in candidate_scans],
        }
        metadata_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest["manifest_json"] = str(metadata_path)
        return manifest


    def _run_residual_validation(self, plan_items: Sequence[PlanItem]) -> list[dict[str, Any]]:
        patterns: list[str] = []
        patterns.extend(self.context.require_zero_hit)
        for item in plan_items:
            if item.status != "cleaned":
                continue
            if item.source_layer in {"historical_index", "repo_reference"}:
                patterns.extend(item.validation_patterns)
        if not patterns:
            return []

        search_roots = [self.context.root]
        if self.context.home != self.context.root:
            search_roots.append(self.context.home)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_pattern in patterns:
            pattern = str(raw_pattern or "").strip()
            if not pattern or pattern in seen:
                continue
            seen.add(pattern)
            matches: list[str] = []
            for root in search_roots:
                if not root.exists():
                    continue
                for candidate in _iter_trace_files(root):
                    if len(matches) >= 20:
                        break
                    if candidate.is_dir():
                        continue
                    try:
                        if candidate.stat().st_size > TRACE_MAX_FILE_BYTES:
                            continue
                    except OSError:
                        continue
                    try:
                        text = candidate.read_text(encoding="utf-8", errors="ignore")
                    except Exception:
                        continue
                    if pattern.lower() in candidate.as_posix().lower():
                        matches.append(candidate.as_posix())
                        continue
                    for line in text.splitlines():
                        if pattern.lower() in line.lower():
                            matches.append(f"{candidate.as_posix()}: {line.strip()[:160]}")
                            break
                if len(matches) >= 20:
                    break
            results.append(
                {
                    "pattern": pattern,
                    "status": "pass" if not matches else "fail",
                    "hit_count": len(matches),
                    "sample_hits": [self._public_text(match) for match in matches[:5]],
                    "command": f"rg -n -S {pattern}",
                }
            )
        return results


    def _write_receipt(self, report: StorageReport) -> dict[str, Any]:
        receipt_dir = self._default_receipt_dir().resolve()
        receipt_dir.mkdir(parents=True, exist_ok=True)
        stamp = cleanup_stamp()
        md_path = receipt_dir / f"cleanup-receipt-{stamp}.md"
        json_path = receipt_dir / f"cleanup-receipt-{stamp}.json"
        receipt = {
            "receipt_dir": self._public_path(receipt_dir),
            "markdown": self._public_path(md_path),
            "json": self._public_path(json_path),
            "backup_dir": report.backup_manifest.get("backup_dir", ""),
            "validation_count": len(report.residual_validation),
        }
        report.receipt = receipt
        from .render import render_markdown

        md_path.write_text(render_markdown(report), encoding="utf-8")
        json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return receipt


    def _execute_command(self, target: CleanupTarget) -> tuple[int, str]:
        if self.context.dry_run or not self.context.apply:
            cmd = target.dry_run_command or target.command
            if not cmd:
                return 0, ""
            return 0, "dry-run"
        cmd = target.command
        if not cmd:
            return 0, ""
        timeout = float(target.metadata.get("timeout") or _command_timeout())
        proc = self.runner.run(
            list(cmd),
            cwd=str(target.cwd) if target.cwd else None,
            timeout=timeout,
            env=command_env(),
        )
        output = (proc.stdout or "").strip()
        if proc.returncode == 124:
            # 超时：交给上层标 failed，别让界面永远停在"正在清理"。
            return 0, f"command failed (timeout {int(timeout)}s)"
        if proc.returncode != 0:
            return 0, output or f"command failed ({proc.returncode})"
        return 0, output


    def _execute_filesystem_target(
        self, target: CleanupTarget
    ) -> tuple[int, list[str], list[tuple[str, str]]]:
        cutoff_ts = time.time() - _effective_cutoff_seconds(target, days_to_keep=self.context.days_to_keep)
        # "清空废纸篓"不能也走 move 到废纸篓：那会把 ~/.Trash 里的东西搬进 ~/.Trash 自己，
        # 每个文件 rename 一次（本机 29k 项 / 5.4 GB，慢得像卡死），而且磁盘一点不释放。
        # 只有把内容真正删掉才是这个目标的本意（2026-11-03 排查"清理好久"时发现）。
        is_trash_dir = any(path == self.context.home / ".Trash" for path in target.paths)
        trash = (target.kind == "trash_tree" and not is_trash_dir) or (
            self.context.prefer_trash and target.kind == "purge_tree"
        )
        move_whole_paths = bool(target.metadata.get("move_whole_paths"))
        return _cleanup_tree(
            target.paths,
            cutoff_ts=cutoff_ts,
            home=self.context.home,
            dry_run=self.context.dry_run or not self.context.apply,
            trash=trash,
            move_whole_paths=move_whole_paths,
        )


    def execute(self, scans: Sequence[TargetScan], plan_items: list[PlanItem]) -> tuple[list[PlanItem], int]:
        actual_reclaimed = 0
        items_by_id = {item.target_id: item for item in plan_items}
        changed_targets: set[str] = set()
        should_apply = not (self.context.dry_run or not self.context.apply)

        for scan in scans:
            # 协作式取消：每处理一个 target 前问一次。取消后**已移走的不会回滚**，
            # 剩下的保持 "planned"，由上层如实报告"还剩几项"。
            if self.should_stop is not None and self.should_stop():
                self.cancelled = True
                break
            target = scan.target
            item = items_by_id[target.target_id]
            if item.status not in {"ready", "planned"}:
                continue

            # 受保护目录：没授权就不执行（否则 du / open 一碰就弹系统授权框）。
            if self.skip_protected_paths and any(
                str(path).startswith(self.skip_protected_paths) for path in target.paths
            ):
                item.status = "skipped"
                item.reason = "protected folder (no full disk access)"
                continue

            if target.kind == "command":
                reclaimed, output = self._execute_command(target)
                item.command_output = output
                item.actual_bytes = reclaimed
                if not should_apply:
                    item.status = "planned"
                    item.reason = "dry-run"
                else:
                    if target.target_id == "docker-prune" and not self._docker_context_is_local():
                        item.status = "skipped"
                        item.reason = "docker context is remote"
                    elif target.required_tools and any(self.runner.which(tool) is None for tool in target.required_tools):
                        item.status = "skipped"
                        item.reason = "missing required tool"
                    elif output.startswith("command failed"):
                        item.status = "failed"
                        item.reason = output
                    else:
                        item.status = "cleaned"
                        item.reason = "command completed"
                if should_apply:
                    actual_reclaimed += reclaimed
                    changed_targets.add(target.target_id)
                continue

            if target.kind == "trash_glob":
                matches = []
                for path in target.paths:
                    matches.extend(
                        _glob_matches(
                            path,
                            tuple(target.metadata.get("patterns") or ()),
                            time.time() - _effective_cutoff_seconds(target, days_to_keep=self.context.days_to_keep),
                            children_only=bool(target.metadata.get("children_only")),
                        )
                    )
                reclaimed = 0
                _trash = core_symbol("move_to_trash")
                for candidate, size in matches:
                    if not (self.context.dry_run or not self.context.apply):
                        try:
                            _trash(candidate, self.context.home)
                        except OSError:
                            continue
                    reclaimed += size
                item.actual_bytes = reclaimed
                item.status = "planned" if (self.context.dry_run or not self.context.apply) else "cleaned"
                label = str(target.metadata.get("label") or "匹配项")
                item.reason = f"{len(matches)} 个{label}" if matches else "没有匹配项"
                if not (self.context.dry_run or not self.context.apply):
                    actual_reclaimed += reclaimed
                    changed_targets.add(target.target_id)
                continue

            if target.kind == "flutter_project":
                if self.runner.which("flutter") is None:
                    item.status = "skipped"
                    item.reason = "missing tool: flutter"
                    continue
                if should_apply:
                    proc = self.runner.run(
                        list(target.command),
                        cwd=str(target.cwd) if target.cwd else None,
                        timeout=_command_timeout(),
                        env=command_env(),
                    )
                    item.command_output = (proc.stdout or "").strip()
                    if proc.returncode != 0:
                        item.reason = f"flutter clean failed ({proc.returncode})"
                        item.status = "failed"
                reclaimed, changed, blocked = self._execute_filesystem_target(
                    CleanupTarget(
                        target_id=target.target_id,
                        name=target.name,
                        category=target.category,
                        kind="purge_tree",
                        paths=target.paths,
                        risk=target.risk,
                        recoverable=target.recoverable,
                        requires_confirmation=target.requires_confirmation,
                        metadata=target.metadata,
                        min_age_days=target.min_age_days,
                    )
                )
                item.actual_bytes = reclaimed
                actual_reclaimed += reclaimed
                if should_apply:
                    changed_targets.add(target.target_id)
                if item.status not in {"failed"}:
                    item.status = "cleaned" if should_apply else "planned"
                    item.reason = "flutter project cleaned" if should_apply else "dry-run"
                continue

            reclaimed, changed, blocked = self._execute_filesystem_target(target)
            item.actual_bytes = reclaimed
            actual_reclaimed += reclaimed
            if should_apply and changed:
                changed_targets.add(target.target_id)
            if not should_apply:
                item.status = "planned"
                item.reason = "dry-run"
            elif blocked and not changed:
                # 一个都没动成功（典型：TCC 拒绝整个目录）→ 这是"跳过"，不是"已清理"。
                # 状态给 skipped 而不是 failed：权限没给不属于内核出错，界面按
                # 「跳过 + 原因」展示才说得通（以前这里恒为 cleaned，还顺手把异常抛成 internal_error）。
                item.status = "skipped"
                path, reason = blocked[0]
                item.reason = f"{reason}: {path}"
            elif blocked:
                item.status = "cleaned"
                path, reason = blocked[0]
                item.reason = f"cleaned; {len(blocked)} path(s) skipped ({reason}: {path})"
            else:
                item.status = "cleaned"
                item.reason = "cleaned" if changed else "nothing to clean"

        self.cache.invalidate(changed_targets)
        # 持久化快照也要失效：清理后磁盘状态变了，下次 audit 不能拿旧报告。
        self.cache.invalidate_all()
        return plan_items, actual_reclaimed


    def _explicit_plan_blockers(self, plan_items: Sequence[PlanItem]) -> list[PlanItem]:
        from .policy import explicit_plan_blockers as _explicit_plan_blockers

        return _explicit_plan_blockers(self, plan_items)


    def _explicit_plan_blockers_impl(self, plan_items: Sequence[PlanItem]) -> list[PlanItem]:
        if not self.context.require_explicit_plan:
            return []
        if self.context.approved_targets:
            return []
        return [
            item
            for item in plan_items
            if item.status == "blocked"
            and item.risk in HIGH_RISK_VALUES
            and item.scope_status == "outside_approved_plan"
            and item.estimated_bytes > 0
        ]


    def clean(self) -> StorageReport:
        from .policy import discover_targets

        targets = discover_targets(self)
        before_scans = self.scan_targets(targets)
        from .policy import plan_targets

        plan_items = plan_targets(self, before_scans)
        from .policy import explicit_plan_blockers

        blockers = explicit_plan_blockers(self, plan_items)
        if blockers:
            target_ids = ", ".join(item.target_id for item in blockers)
            raise ExplicitPlanRequiredError(f"explicit approved target list required before apply: {target_ids}")
        before_free = shutil.disk_usage(self.context.root).free
        backup_manifest = self._build_backup_manifest(before_scans, plan_items)
        plan_items, reclaimed = self.execute(before_scans, plan_items)
        after_scans = self.scan_targets(targets)
        after_free = shutil.disk_usage(self.context.root).free
        report = self._make_report(
            mode="clean",
            before_scans=before_scans,
            after_scans=after_scans,
            plan_items=plan_items,
            actual_reclaimed_bytes=reclaimed,
            before_free_bytes=before_free,
            after_free_bytes=after_free,
            notes=self._collect_notes(plan_items, after_scans),
            backup_manifest=backup_manifest,
            residual_validation=self._run_residual_validation(plan_items),
        )
        if self.context.apply and not self.context.dry_run:
            report.receipt = self._write_receipt(report)
        return report
