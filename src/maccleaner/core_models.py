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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence


def core_symbol(name: str):
    """从 ``maccleaner.core`` 动态取符号。

    core.py 拆分后只做 re-export，而测试会 monkeypatch ``maccleaner.core`` 上的
    ``move_to_trash`` / ``_access_blocker`` / ``COMMAND_TIMEOUT_SECONDS``。
    这里延迟读 core 模块（运行时它已加载完），保证 patch 对底层实现可见。
    """
    from . import core as _core

    return getattr(_core, name)


DEFAULT_SYSTEM_ROOTS: tuple[Path, ...] = (
    Path("/Library"),
    Path("/private/var/tmp"),
    Path("/private/var/db/receipts"),
    Path("/tmp"),
)
DEFAULT_PUBLIC_ROOTS: tuple[Path, ...] = (
    Path("/Applications"),
    Path("/Library"),
    Path("/System"),
    Path("/private/var/db/receipts"),
    Path("/private/var/tmp"),
    Path("/tmp"),
)

SOURCE_LAYERS = {
    "active_trigger",
    "runtime_artifact",
    "repo_reference",
    "historical_index",
    "user_data",
    "protected_session",
}
PROTECTIONS = {"normal", "exact_confirm", "approved_plan", "blocked"}
ROLLBACK_STRATEGIES = {"none", "trash", "backup_manifest", "copy_backup"}
PROFILES = {"generic", "repo-evidence"}
HIGH_RISK_VALUES = {"medium", "high"}
TEXT_BACKUP_SUFFIXES = {
    ".bash",
    ".command",
    ".conf",
    ".csv",
    ".ini",
    ".json",
    ".jsonl",
    ".log",
    ".md",
    ".plist",
    ".py",
    ".sh",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
    ".zsh",
}
TRACE_TEXT_SUFFIXES = TEXT_BACKUP_SUFFIXES | {".xml", ".env", ".profile"}
TRACE_SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "target",
    "dist",
    "out",
}
SMALL_TEXT_BACKUP_BYTES = 256 * 1024
MAX_HASH_BYTES = 64 * 1024 * 1024
TRACE_MAX_FILE_BYTES = 1024 * 1024


def cleanup_stamp() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def public_display_path(path: Path, *, home: Path, root: Path, public_roots: Sequence[Path]) -> str:
    resolved = path.expanduser().resolve()
    home_resolved = home.expanduser().resolve()
    root_resolved = root.expanduser().resolve()
    public_root_paths = tuple(public_root.expanduser().resolve() for public_root in public_roots)
    if root_resolved != home_resolved and resolved == root_resolved:
        return "<root>"
    if root_resolved != home_resolved and _is_relative_to(resolved, root_resolved):
        rel = resolved.relative_to(root_resolved)
        return "<root>" if str(rel) == "." else f"<root>/{rel.as_posix()}"
    if resolved == home_resolved:
        return "~"
    if _is_relative_to(resolved, home_resolved):
        rel = resolved.relative_to(home_resolved)
        return "~" if str(rel) == "." else f"~/{rel.as_posix()}"
    for public_root in public_root_paths:
        if resolved == public_root or _is_relative_to(resolved, public_root):
            return resolved.as_posix()
    return f"<external>/{resolved.name}" if resolved.name else "<external>"


def public_text(text: str, *, home: Path, root: Path, public_roots: Sequence[Path]) -> str:
    value = str(text)
    path_candidates = sorted(
        {home.expanduser().resolve(), root.expanduser().resolve()},
        key=lambda item: len(item.as_posix()),
        reverse=True,
    )
    for candidate in path_candidates:
        raw = candidate.as_posix()
        if raw and raw in value:
            value = value.replace(raw, public_display_path(candidate, home=home, root=root, public_roots=public_roots))
    value = re.sub(r"/Users/[^\s:'\"]+", "~", value)

    def repl(match: re.Match[str]) -> str:
        token = match.group(0)
        try:
            candidate = Path(token).expanduser().resolve()
        except Exception:
            return "<external>"
        public = public_display_path(candidate, home=home, root=root, public_roots=public_roots)
        if public.startswith("<external>"):
            return public
        return public

    return re.sub(r"(?<![A-Za-z0-9._-])/(?:[A-Za-z0-9._~.-]+(?:/[A-Za-z0-9._~.-]+)*)", repl, value)


def public_note(
    note: str,
    *,
    home: Path | None = None,
    root: Path | None = None,
    public_roots: Sequence[Path] = DEFAULT_PUBLIC_ROOTS,
) -> str:
    if note.startswith("container_bundle_id="):
        return "container_bundle_id=<redacted>"
    if note.startswith("non_owner_path="):
        return "non_owner_path=<redacted>"
    if note.startswith("protected_path="):
        return "protected_path=<redacted>"
    if home is not None and root is not None:
        return public_text(note, home=home, root=root, public_roots=public_roots)
    return note


def report_public_roots(context: "StorageContext") -> tuple[Path, ...]:
    seen: set[str] = set()
    roots: list[Path] = []
    for raw_root in (*DEFAULT_PUBLIC_ROOTS, *context.system_roots):
        resolved = raw_root.expanduser().resolve()
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        roots.append(resolved)
    return tuple(roots)


def _validated_choice(value: str, allowed: set[str], fallback: str) -> str:
    return value if value in allowed else fallback


def _validate_materialized_output_path(path: Path | None, label: str) -> None:
    if path is None:
        return
    text = str(path)
    if "$(" in text or "`" in text:
        raise ValueError(f"{label} must be a materialized path, not a literal shell substitution: {text}")


def _safe_relpath(path: Path, roots: Sequence[Path]) -> str:
    for root in roots:
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except Exception:
            continue
    return re.sub(r"[^A-Za-z0-9._/-]+", "_", str(path.resolve()).lstrip("/"))


def _is_probably_text_file(path: Path, limit: int = 4096) -> bool:
    if path.suffix.lower() in TEXT_BACKUP_SUFFIXES:
        return True
    try:
        sample = path.read_bytes()[:limit]
    except Exception:
        return False
    return b"\0" not in sample


def _sha256_for_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _protected_session_reason(path: Path) -> str:
    parts = [part.lower() for part in path.parts]
    lower = path.as_posix().lower()
    if ".ssh" in parts:
        return "ssh identity material is protected"
    if "keychains" in parts or "keychain" in lower:
        return "keychain material is protected"

    # **通用规则**：不按浏览器品牌判断。
    # 之前只护 Firefox 与 OpenAI/ChatGPT，Chrome / Safari / Edge / 各 App 内嵌 WebView
    # 的 Cookies、Login Data、Local Storage、WebsiteData 全部漏网
    # （2026-10-24 审计：`~/Library/Safari/LocalStorage`、`.../Containers/*/Data/Library/Cookies`
    #   `_protected_session_reason` 都返回空）。
    session_markers = (
        "cookies",              # Cookies 目录 / *.binarycookies / Cookies.sqlite
        "logins.json",
        "key4.db",
        "login data",
        "session storage",
        "local storage",
        "localstorage",          # Safari/LocalStorage（无空格）
        "session storage",
        "sessionstorage",
        "sessionstore-backups",
        "storage/default",
        "websitedata",
        "safari/databases",
        "history.db",
    )
    if any(marker in lower for marker in session_markers):
        return "browser identity/session material is protected"
    if "application support" in lower and ("token" in lower or "session" in lower):
        return "application token/session data is protected"
    return ""


def _first_protected_session_path(root: Path, limit: int = 500) -> tuple[Path, str] | None:
    direct_reason = _protected_session_reason(root)
    if direct_reason:
        return root, direct_reason
    if not root.exists() or root.is_file() or root.is_symlink():
        return None
    checked = 0
    for child, _st in walk_files(root):
        checked += 1
        reason = _protected_session_reason(child)
        if reason:
            return child, reason
        if checked >= limit:
            break
    return None


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def human_bytes(value: int) -> str:
    if value <= 0:
        return "0 B"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    size = float(value)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TiB"


def expand_path(value: str | Path, home: Path) -> Path:
    text = str(value)
    if text.startswith("~"):
        return Path(text.replace("~", str(home), 1)).expanduser().resolve()
    return Path(text).expanduser().resolve()


def expand_patterns(values: Iterable[str | Path], home: Path) -> tuple[Path, ...]:
    out: list[Path] = []
    seen: set[str] = set()
    for raw in values:
        expanded = str(raw).replace("~", str(home), 1) if str(raw).startswith("~") else str(raw)
        matches = glob.glob(expanded)
        if matches:
            for match in matches:
                resolved = Path(match).expanduser().resolve()
                key = str(resolved)
                if key not in seen:
                    out.append(resolved)
                    seen.add(key)
        else:
            resolved = Path(expanded).expanduser().resolve()
            key = str(resolved)
            if key not in seen:
                out.append(resolved)
                seen.add(key)
    return tuple(out)


def walk_files(root: Path) -> Iterable[tuple[Path, os.stat_result]]:
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            if current.is_symlink():
                continue
            if current.is_file():
                yield current, current.stat()
                continue
            if current.is_dir():
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            stack.append(Path(entry.path))
                except PermissionError:
                    continue
        except FileNotFoundError:
            continue
        except PermissionError:
            continue


def file_older_than(stat_result: os.stat_result, cutoff_ts: float | None) -> bool:
    if cutoff_ts is None:
        return True
    return float(stat_result.st_mtime) <= cutoff_ts


def unique_trash_path(trash_root: Path, source: Path) -> Path:
    trash_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    token = uuid.uuid4().hex[:8]
    base = source.name or "item"
    candidate = trash_root / f"{base}.{stamp}.{token}"
    index = 1
    while candidate.exists():
        candidate = trash_root / f"{base}.{stamp}.{token}.{index}"
        index += 1
    return candidate


def move_to_trash(source: Path, home: Path) -> Path:
    trash_root = home / ".Trash"
    destination = unique_trash_path(trash_root, source)
    shutil.move(str(source), str(destination))
    return destination


def remove_path(source: Path) -> None:
    if source.is_dir() and not source.is_symlink():
        shutil.rmtree(source)
    else:
        source.unlink(missing_ok=True)


def _glob_matches(
    root: Path, patterns: Sequence[str], cutoff_ts: float, *, children_only: bool
) -> list[tuple[Path, int]]:
    """按文件名通配匹配（且早于 cutoff）的候选，`children_only` 时只看直接子项。

    为什么需要它：`~/Downloads/*.dmg` 这类目标只该动**安装包**，不能碰同一目录里的
    文档；而 iOS 备份是"每个子目录一个备份"，必须整目录搬走，不能删里面的文件。
    """
    import fnmatch

    found: list[tuple[Path, int]] = []
    if not root.exists():
        return found

    def size_of(path: Path) -> int:
        if path.is_dir() and not path.is_symlink():
            return int(tree_stats(path, cutoff_ts=None)["total_bytes"])
        try:
            return _accounted_size(path.stat())
        except OSError:
            return 0

    def older(path: Path) -> bool:
        try:
            return file_older_than(path.stat(), cutoff_ts)
        except OSError:
            return False

    if children_only:
        try:
            children = list(root.iterdir())
        except OSError:
            return found
        for child in children:
            if any(fnmatch.fnmatch(child.name, pattern) for pattern in patterns) and older(child):
                found.append((child, size_of(child)))
        return found

    for dirpath, _dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        for filename in filenames:
            if not any(fnmatch.fnmatch(filename, pattern) for pattern in patterns):
                continue
            candidate = current / filename
            if older(candidate):
                found.append((candidate, size_of(candidate)))
    return found


def _glob_stats(
    roots: Sequence[Path], patterns: Sequence[str], cutoff_ts: float, *, children_only: bool
) -> dict[str, Any]:
    total_bytes = 0
    eligible_bytes = 0
    count = 0
    for root in roots:
        for path, size in _glob_matches(root, patterns, cutoff_ts, children_only=children_only):
            total_bytes += size
            eligible_bytes += size
            count += 1
    return {
        "total_bytes": total_bytes,
        "eligible_bytes": eligible_bytes,
        "total_files": count,
        "eligible_files": count,
        "count": count,
        "newest_mtime": None,
        "oldest_mtime": None,
    }


def tree_stats(root: Path, *, cutoff_ts: float | None) -> dict[str, Any]:
    total_bytes = 0
    eligible_bytes = 0
    total_files = 0
    eligible_files = 0
    newest_mtime: float | None = None
    oldest_mtime: float | None = None
    existing_paths: list[str] = []

    if not root.exists():
        return {
            "exists": False,
            "existing_paths": [],
            "total_bytes": 0,
            "eligible_bytes": 0,
            "total_files": 0,
            "eligible_files": 0,
            "newest_mtime": None,
            "oldest_mtime": None,
        }

    existing_paths.append(str(root))

    if root.is_file() or root.is_symlink():
        try:
            st = root.stat()
        except FileNotFoundError:
            return {
                "exists": False,
                "existing_paths": [],
                "total_bytes": 0,
                "eligible_bytes": 0,
                "total_files": 0,
                "eligible_files": 0,
                "newest_mtime": None,
                "oldest_mtime": None,
            }
        total_bytes += _accounted_size(st)
        total_files += 1
        eligible_bytes += _accounted_size(st) if file_older_than(st, cutoff_ts) else 0
        eligible_files += 1 if file_older_than(st, cutoff_ts) else 0
        newest_mtime = float(st.st_mtime)
        oldest_mtime = float(st.st_mtime)
    else:
        for file_path, st in walk_files(root):
            total_files += 1
            size = _accounted_size(st)
            total_bytes += size
            newest_mtime = float(st.st_mtime) if newest_mtime is None else max(newest_mtime, float(st.st_mtime))
            oldest_mtime = float(st.st_mtime) if oldest_mtime is None else min(oldest_mtime, float(st.st_mtime))
            if file_older_than(st, cutoff_ts):
                eligible_files += 1
                eligible_bytes += size

    return {
        "exists": True,
        "existing_paths": existing_paths,
        "total_bytes": total_bytes,
        "eligible_bytes": eligible_bytes,
        "total_files": total_files,
        "eligible_files": eligible_files,
        "newest_mtime": newest_mtime,
        "oldest_mtime": oldest_mtime,
    }


def _merge_stats(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """归并多个 tree_stats 结果。串行/并发共用，杜绝两套统计逻辑漂移。

    first-principles: tree_stats 的每个数值字段都可结合——
    字节/计数相加，mtime 取 max/min，路径并集，exists 取任一为真。
    """
    parts = [p for p in parts if p and p.get("exists")]
    if not parts:
        return {
            "exists": False,
            "existing_paths": [],
            "total_bytes": 0,
            "eligible_bytes": 0,
            "total_files": 0,
            "eligible_files": 0,
            "newest_mtime": None,
            "oldest_mtime": None,
        }
    existing: list[str] = []
    total = eligible = total_files = eligible_files = 0
    newest: float | None = None
    oldest: float | None = None
    for part in parts:
        existing.extend(part.get("existing_paths", []))
        total += int(part["total_bytes"])
        eligible += int(part["eligible_bytes"])
        total_files += int(part["total_files"])
        eligible_files += int(part["eligible_files"])
        if part.get("newest_mtime") is not None:
            newest = float(part["newest_mtime"]) if newest is None else max(newest, float(part["newest_mtime"]))
        if part.get("oldest_mtime") is not None:
            oldest = float(part["oldest_mtime"]) if oldest is None else min(oldest, float(part["oldest_mtime"]))
    return {
        "exists": True,
        "existing_paths": existing,
        "total_bytes": total,
        "eligible_bytes": eligible,
        "total_files": total_files,
        "eligible_files": eligible_files,
        "newest_mtime": newest,
        "oldest_mtime": oldest,
    }


def tree_stats_parallel(
    root: Path, *, cutoff_ts: float | None, max_workers: int = 4
) -> dict[str, Any]:
    """tree_stats 的并发版：顶层子目录并行，归并结果与串行逐字段相等。

    只对 root 的**直接子目录**开线程，每个线程内部仍调用原 tree_stats 走完整
    walk_files 深度遍历——因此符号链接/权限/DFS 语义与串行完全一致。
    顶层文件与 root 自身的文件数很少，串行处理即可，避免任务切分过碎。
    """
    if not root.exists():
        return _merge_stats([])
    if root.is_file() or root.is_symlink() or max_workers <= 1:
        return tree_stats(root, cutoff_ts=cutoff_ts)

    try:
        with os.scandir(root) as entries:
            children = [Path(e.path) for e in entries if not e.is_symlink() and e.is_dir()]
    except (PermissionError, FileNotFoundError):
        return tree_stats(root, cutoff_ts=cutoff_ts)
    if not children:
        return tree_stats(root, cutoff_ts=cutoff_ts)

    parts: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(tree_stats, child, cutoff_ts=cutoff_ts)
            for child in children
        ]
        for future in futures:
            parts.append(future.result())

    # root 顶层直属文件（不含子目录）：串行计入，保证与串行版一致。
    top_files_bytes = 0
    top_files_count = 0
    top_eligible_bytes = 0
    top_eligible_files = 0
    top_newest: float | None = None
    top_oldest: float | None = None
    try:
        with os.scandir(root) as entries:
            for e in entries:
                if e.is_file() and not e.is_symlink():
                    st = e.stat()
                    size = _accounted_size(st)
                    top_files_bytes += size
                    top_files_count += 1
                    old = file_older_than(st, cutoff_ts)
                    if old:
                        top_eligible_bytes += size
                        top_eligible_files += 1
                    mtime = float(st.st_mtime)
                    top_newest = mtime if top_newest is None else max(top_newest, mtime)
                    top_oldest = mtime if top_oldest is None else min(top_oldest, mtime)
    except (PermissionError, FileNotFoundError):
        pass
    merged = _merge_stats(parts)
    merged["total_bytes"] += top_files_bytes
    merged["eligible_bytes"] += top_eligible_bytes
    merged["total_files"] += top_files_count
    merged["eligible_files"] += top_eligible_files
    if top_newest is not None:
        merged["newest_mtime"] = top_newest if merged["newest_mtime"] is None else max(merged["newest_mtime"], top_newest)
    if top_oldest is not None:
        merged["oldest_mtime"] = top_oldest if merged["oldest_mtime"] is None else min(merged["oldest_mtime"], top_oldest)
    # 串行版只把 root 自身放进 existing_paths，并发版必须对齐这个语义。
    merged["existing_paths"] = [str(root)]
    return merged


def _matches_name(value: str, needles: Sequence[str]) -> bool:
    lower = value.lower()
    return any(needle and needle.lower() in lower for needle in needles)


def _read_bundle_id(app_path: Path) -> str:
    info = app_path / "Contents" / "Info.plist"
    if not info.exists():
        return ""
    try:
        with info.open("rb") as fh:
            data = plistlib.load(fh)
        return str(data.get("CFBundleIdentifier", "") or "")
    except Exception:
        return ""


def _read_container_bundle_id(container_path: Path) -> str:
    metadata = container_path / ".com.apple.containermanagerd.metadata.plist"
    if not metadata.exists():
        return ""
    try:
        with metadata.open("rb") as fh:
            data = plistlib.load(fh)
        return str(data.get("MCMMetadataIdentifier", "") or "")
    except Exception:
        return ""



def _accounted_size(st) -> int:  # noqa: ANN001 - os.stat_result
    """单个文件"算多大"：取**表观大小与实际分配块的较小值**。

    为什么不能只用 `st_size`（2026-10-20 用户报"为什么有 2TB"）：
    Docker Desktop 的 `Docker.raw` 是**稀疏文件**——表观 1.8 TB，实际只占 69 MB。
    只按 `st_size` 统计会把整页数字吹大 2 万倍。
    也不能只用 `st_blocks*512`：小文件会按 4 KB 块算，1 KB 的文件被算成 4 KB。
    """
    apparent = int(getattr(st, "st_size", 0) or 0)
    if not hasattr(st, "st_blocks"):
        return apparent          # 没有块信息（罕见文件系统）才退回表观大小
    allocated = int(getattr(st, "st_blocks", 0) or 0) * 512
    # 注意：`st_blocks == 0` 表示"这块空间根本没被分配"（纯稀疏），此时就是 0，不能退回表观大小。
    return min(apparent, allocated)



def _allocated_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_file():
            st = path.stat()
            return int(getattr(st, "st_blocks", 0) * 512) or int(st.st_size)
        for file_path, st in walk_files(path):
            total += int(getattr(st, "st_blocks", 0) * 512) or int(st.st_size)
    except Exception:
        return 0
    return total


def _find_non_owner_paths(root: Path, owner_uid: int, limit: int = 10) -> list[str]:
    mismatches: list[str] = []
    try:
        for current, st in walk_files(root):
            if int(st.st_uid) != owner_uid:
                mismatches.append(str(current))
                if len(mismatches) >= limit:
                    break
    except Exception:
        return mismatches
    return mismatches


def _shallow_children(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    try:
        return [Path(child.path) for child in os.scandir(root)]
    except PermissionError:
        return []


def _find_matching_children(root: Path, needles: Sequence[str]) -> list[Path]:
    matches: list[Path] = []
    if not root.exists():
        return matches
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                candidate = Path(entry.path)
                if _matches_name(candidate.name, needles):
                    matches.append(candidate)
    except PermissionError:
        pass
    return matches


def _denied_reason(exc: OSError) -> str:
    """把文件系统异常翻成"用户能照做"的一句话。

    背景（2026-11-03 用户截图）：`~/Library/Caches/com.apple.Safari` 这类 Apple 应用的
    数据目录受 TCC 保护，没有「完全磁盘访问权限」时 rename/readdir 都返回 **EPERM**。
    原始信息 `[Errno 1] Operation not permitted` 看不出该做什么，这里直说缺哪个权限。
    """
    if exc.errno in (errno.EPERM, errno.EACCES):
        return "permission denied (needs full disk access)"
    return f"{type(exc).__name__}: {exc.strerror or exc}"


def _access_blocker(path: Path) -> str | None:
    """目录能不能读？能返回 None，不能返回原因。

    为什么要在动手前探一次：`shutil.move` 的 rename 被 TCC 拒绝后会**兜底走 copytree**，
    于是先复制整棵树、再在中途撞上 EPERM——既慢又留下半份副本（用户看到的就是
    "清理了好久，然后报错"）。
    """
    try:
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError as exc:
        return _denied_reason(exc)
    return None


def _cleanup_tree(
    roots: Sequence[Path],
    *,
    cutoff_ts: float,
    home: Path,
    dry_run: bool,
    trash: bool,
    move_whole_paths: bool,
) -> tuple[int, list[str], list[tuple[str, str]]]:
    """清理若干 root。

    返回 `(reclaimed, changed, blocked)`；`blocked` 是 `(path, reason)` 列表。
    **单个 root 权限不足只记录、不抛出**：否则一个 Safari 缓存目录就能把整批
    清理变成 `internal_error`，前面已经移走的也不会出现在报告里。
    """
    reclaimed = 0
    changed: list[str] = []
    blocked: list[tuple[str, str]] = []
    _move_to_trash = core_symbol("move_to_trash")
    _access_blocker_fn = core_symbol("_access_blocker")

    def record(path: Path) -> None:
        changed.append(str(path))

    def block(path: Path, reason: str) -> None:
        # 只留前 20 条：一个目录上千个 EPERM 时，报告没必要被刷满。
        if len(blocked) < 20:
            blocked.append((str(path), reason))

    for root in roots:
        if not root.exists():
            continue

        if root.is_file() or root.is_symlink():
            try:
                stat_result = root.stat()
            except FileNotFoundError:
                continue
            if file_older_than(stat_result, cutoff_ts):
                if not dry_run:
                    try:
                        if trash:
                            _move_to_trash(root, home)
                        else:
                            remove_path(root)
                    except OSError as exc:
                        block(root, _denied_reason(exc))
                        continue
                    if not trash:
                        reclaimed += _accounted_size(stat_result)
                record(root)
            continue

        # 目录：先确认读得动，再决定"整棵搬走"还是"逐文件搬"。
        reason = _access_blocker_fn(root)
        if reason is not None:
            block(root, reason)
            continue

        if trash and move_whole_paths:
            # High-risk approved paths are safest when moved as a whole unit.
            # 这里不再 `list(walk_files(root))` 预遍历——rename 一个目录是 O(1)，
            # 而全树遍历几十万文件要几十秒（用户 2026-11-03 反馈的"清理好久"）。
            record(root)
            if not dry_run:
                try:
                    _move_to_trash(root, home)
                except OSError as exc:
                    changed.pop()
                    block(root, _denied_reason(exc))
            continue

        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            current_dir = Path(dirpath)
            for filename in filenames:
                candidate = current_dir / filename
                try:
                    stat_result = candidate.stat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    block(candidate, _denied_reason(exc))
                    continue
                if not file_older_than(stat_result, cutoff_ts):
                    continue
                if not dry_run:
                    try:
                        if trash:
                            _move_to_trash(candidate, home)
                        else:
                            remove_path(candidate)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        block(candidate, _denied_reason(exc))
                        continue
                    if not trash:
                        reclaimed += _accounted_size(stat_result)
                record(candidate)
            if current_dir == root:
                continue
            try:
                if not any(current_dir.iterdir()):
                    if not dry_run:
                        if trash:
                            _move_to_trash(current_dir, home)
                        else:
                            remove_path(current_dir)
                    record(current_dir)
            except FileNotFoundError:
                continue
            except OSError as exc:
                block(current_dir, _denied_reason(exc))
                continue

    return reclaimed, changed, blocked


def _trace_needles(target_path: Path, keyword: str) -> tuple[str, ...]:
    values = [
        keyword,
        target_path.name,
        target_path.as_posix(),
        str(target_path),
    ]
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip().lower()
        if len(text) < 2 or text in seen:
            continue
        out.append(text)
        seen.add(text)
    return tuple(out)


def _normalize_trace_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _compact_trace_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _match_text(text: str, needles: Sequence[str]) -> str:
    lower = text.lower()
    normalized = _normalize_trace_text(text)
    compact = _compact_trace_text(text)
    for needle in needles:
        if not needle:
            continue
        if needle in lower:
            return needle
        needle_norm = _normalize_trace_text(needle)
        if needle_norm and needle_norm in normalized:
            return needle
        needle_compact = _compact_trace_text(needle)
        if needle_compact and needle_compact in compact:
            return needle
    return ""


def _read_match(path: Path, needles: Sequence[str]) -> tuple[str, str] | None:
    if not path.exists() or path.is_dir():
        return None
    try:
        if path.stat().st_size > TRACE_MAX_FILE_BYTES:
            return None
    except OSError:
        return None
    if path.suffix.lower() not in TRACE_TEXT_SUFFIXES and path.name not in {"Dockerfile", ".zshrc", ".zprofile", ".bashrc", ".bash_profile", ".profile"}:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    matched = _match_text(path.name, needles) or _match_text(text, needles)
    if not matched:
        return None
    for line in text.splitlines():
        if matched in line.lower():
            return matched, line.strip()[:240]
    return matched, path.name


def _iter_trace_files(root: Path, max_files: int = 2000) -> Iterable[Path]:
    if not root.exists():
        return []
    files: list[Path] = []
    if root.is_file():
        return [root]
    count = 0
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in TRACE_SKIP_DIRS and not name.startswith(".git")]
        for filename in filenames:
            path = Path(current) / filename
            files.append(path)
            count += 1
            if count >= max_files:
                return files
    return files


@dataclass(frozen=True)
class StorageContext:
    home: Path
    root: Path
    days_to_keep: int = 7
    dry_run: bool = True
    apply: bool = False
    yes: bool = False
    include_system: bool = False
    confirm_targets: frozenset[str] = frozenset()
    approved_targets: frozenset[str] = frozenset()
    include_hidden_home: bool = False
    flutter_search_root: Path | None = None
    app_path: Path | None = None
    receipt_dir: Path | None = None
    backup_dir: Path | None = None
    require_zero_hit: tuple[str, ...] = ()
    profile: str = "generic"
    state_root: Path | None = None
    require_explicit_plan: bool = False
    enforce_approved_scope: bool = False
    # 本地界面用：缓存/日志这类 `purge_tree` 目标也**移入废纸篓**（产品承诺"可恢复"）。
    # 命令行默认关闭，保持既有语义不变——否则脚本用户的磁盘不会释放，行为会被悄悄改掉。
    prefer_trash: bool = False
    system_roots: tuple[Path, ...] = field(default_factory=lambda: DEFAULT_SYSTEM_ROOTS)
    # 扫描缓存（可选优化）：默认关闭，仅在显式 --use-cache 时生效，保证向后兼容。
    use_cache: bool = False
    cache_refresh: bool = False
    cache_ttl_seconds: int = 300
    parallel_scan: bool = False
    scan_workers: int = 4


@dataclass(frozen=True)
class CleanupTarget:
    target_id: str
    name: str
    category: str
    kind: str
    paths: tuple[Path, ...] = ()
    risk: str = "low"
    recoverable: bool = True
    requires_confirmation: bool = False
    required_tools: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    dry_run_command: tuple[str, ...] = ()
    cwd: Path | None = None
    min_age_days: int = 7
    source_layer: str = "runtime_artifact"
    protection: str = "normal"
    rollback_strategy: str = "none"
    validation_patterns: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


class ExplicitPlanRequiredError(RuntimeError):
    """Raised when apply mode is asked to proceed without an exact approved plan."""


def _effective_cutoff_seconds(target: CleanupTarget, *, days_to_keep: int) -> int:
    effective_days = target.min_age_days if target.min_age_days >= 0 else days_to_keep
    return max(0, effective_days) * 24 * 60 * 60


@dataclass
class TargetScan:
    target: CleanupTarget
    exists: bool
    total_bytes: int
    eligible_bytes: int
    total_files: int
    eligible_files: int
    newest_mtime: float | None
    oldest_mtime: float | None
    existing_paths: tuple[str, ...] = ()
    missing_paths: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass
class PlanItem:
    target_id: str
    name: str
    category: str
    kind: str
    risk: str
    status: str
    reason: str
    estimated_bytes: int
    actual_bytes: int = 0
    paths: tuple[str, ...] = ()
    command_output: str = ""
    requires_confirmation: bool = False
    recoverable: bool = True
    scope_status: str = "in_scope"
    source_layer: str = "runtime_artifact"
    protection: str = "normal"
    rollback_strategy: str = "none"
    validation_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeFacts:
    missing_tools: tuple[str, ...] = ()
    docker_context_local: bool | None = None


@dataclass
class TraceFinding:
    source_layer: str
    source: str
    path: str
    matched: str
    evidence: str
    reason: str
    target_id: str = ""


@dataclass
class TraceReport:
    created_at: str
    mode: str
    home: str
    root: str
    target_path: str
    keyword: str
    findings: list[TraceFinding]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at,
            "mode": self.mode,
            "home": self.home,
            "root": self.root,
            "target_path": self.target_path,
            "keyword": self.keyword,
            "findings": [finding.__dict__ for finding in self.findings],
            "summary": self.summary,
        }


@dataclass
class StorageReport:
    created_at: str
    mode: str
    home: str
    root: str
    days_to_keep: int
    dry_run: bool
    apply_requested: bool
    before_free_bytes: int
    after_free_bytes: int
    before_total_bytes: int
    after_total_bytes: int
    estimated_reclaimed_bytes: int
    actual_reclaimed_bytes: int
    top_consumers: list[dict[str, Any]]
    plan_items: list[PlanItem]
    notes: list[str] = field(default_factory=list)
    approved_targets: tuple[str, ...] = ()
    backup_manifest: dict[str, Any] = field(default_factory=dict)
    residual_validation: list[dict[str, Any]] = field(default_factory=list)
    receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at,
            "mode": self.mode,
            "home": self.home,
            "root": self.root,
            "days_to_keep": self.days_to_keep,
            "dry_run": self.dry_run,
            "apply_requested": self.apply_requested,
            "before_free_bytes": self.before_free_bytes,
            "after_free_bytes": self.after_free_bytes,
            "before_total_bytes": self.before_total_bytes,
            "after_total_bytes": self.after_total_bytes,
            "estimated_reclaimed_bytes": self.estimated_reclaimed_bytes,
            "actual_reclaimed_bytes": self.actual_reclaimed_bytes,
            "top_consumers": self.top_consumers,
            "plan_items": [plan_item_to_dict(item) for item in self.plan_items],
            "notes": list(self.notes),
            "approved_targets": list(self.approved_targets),
            "backup_manifest": self.backup_manifest,
            "residual_validation": self.residual_validation,
            "receipt": self.receipt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StorageReport":
        """从 to_dict() 的序列化结果还原，供缓存命中直接返回。"""
        return cls(
            created_at=data["created_at"],
            mode=data["mode"],
            home=data["home"],
            root=data["root"],
            days_to_keep=int(data["days_to_keep"]),
            dry_run=bool(data["dry_run"]),
            apply_requested=bool(data["apply_requested"]),
            before_free_bytes=int(data["before_free_bytes"]),
            after_free_bytes=int(data["after_free_bytes"]),
            before_total_bytes=int(data["before_total_bytes"]),
            after_total_bytes=int(data["after_total_bytes"]),
            estimated_reclaimed_bytes=int(data["estimated_reclaimed_bytes"]),
            actual_reclaimed_bytes=int(data["actual_reclaimed_bytes"]),
            top_consumers=list(data.get("top_consumers", [])),
            plan_items=[plan_item_from_dict(item) for item in data.get("plan_items", [])],
            notes=list(data.get("notes", [])),
            approved_targets=tuple(data.get("approved_targets", ())),
            backup_manifest=dict(data.get("backup_manifest", {})),
            residual_validation=list(data.get("residual_validation", [])),
            receipt=dict(data.get("receipt", {})),
        )


def plan_item_from_dict(data: dict[str, Any]) -> "PlanItem":
    return PlanItem(
        target_id=data["target_id"],
        name=data["name"],
        category=data["category"],
        kind=data["kind"],
        risk=data["risk"],
        status=data["status"],
        reason=data.get("reason", ""),
        estimated_bytes=int(data.get("estimated_bytes", 0)),
        actual_bytes=int(data.get("actual_bytes", 0)),
        paths=tuple(data.get("paths", ())),
        command_output=data.get("command_output", ""),
        requires_confirmation=bool(data.get("requires_confirmation", False)),
        recoverable=bool(data.get("recoverable", True)),
        scope_status=data.get("scope_status", "in_scope"),
        source_layer=data.get("source_layer", "runtime_artifact"),
        protection=data.get("protection", "normal"),
        rollback_strategy=data.get("rollback_strategy", "none"),
        validation_patterns=tuple(data.get("validation_patterns", ())),
    )


def plan_item_to_dict(item: PlanItem) -> dict[str, Any]:
    return {
        "target_id": item.target_id,
        "name": item.name,
        "category": item.category,
        "kind": item.kind,
        "risk": item.risk,
        "status": item.status,
        "reason": item.reason,
        "estimated_bytes": item.estimated_bytes,
        "actual_bytes": item.actual_bytes,
        "paths": list(item.paths),
        "command_output": item.command_output,
        "requires_confirmation": item.requires_confirmation,
        "recoverable": item.recoverable,
        "scope_status": item.scope_status,
        "source_layer": item.source_layer,
        "protection": item.protection,
        "rollback_strategy": item.rollback_strategy,
        "validation_patterns": list(item.validation_patterns),
    }


# 命令类目标（brew / docker / xcrun / flutter）的**硬超时**。
# 2026-10-20 用户报"点清理一直转"：`brew cleanup` 会自动更新（走网络），
# 网络一卡就永久阻塞在 subprocess 里，界面停在"正在清理"——超时是必须的兜底。
COMMAND_TIMEOUT_SECONDS = 600


def command_env() -> dict[str, str]:
    """命令目标的子进程环境：关掉会自动联网/等待输入的开关。

    - `HOMEBREW_NO_AUTO_UPDATE`：brew 默认会在每条命令前自动 update（可能几分钟甚至卡住）；
    - `HOMEBREW_NO_ANALYTICS` / `NO_ENV_HINTS`：少联网、少噪声；
    - `GIT_TERMINAL_PROMPT=0`：brew tap 走 git 时不要把进程卡在"输入用户名"；
    - `DOCKER_CLI_HINTS=false`：docker 首次运行不要提示。
    """
    env = dict(os.environ)
    env.update(
        {
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_ANALYTICS": "1",
            "HOMEBREW_NO_ENV_HINTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "DOCKER_CLI_HINTS": "false",
        }
    )
    return env


class CommandTimeoutResult:
    """`subprocess.TimeoutExpired` 的替代返回值，形状与 `CompletedProcess` 一致。"""

    returncode = 124
    stdout = ""
    stderr = ""

    def __init__(self, timeout: float) -> None:
        self.stdout = ""
        self.stderr = f"timeout after {int(timeout)}s"


class CommandRunner:
    def which(self, name: str) -> str | None:  # pragma: no cover - overridden by fake runner in tests
        return shutil.which(name)

    def run(  # noqa: ANN001
        self,
        args,
        *,
        capture_output=True,
        text=True,
        check=False,
        cwd=None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ):
        try:
            return subprocess.run(
                list(args),
                capture_output=capture_output,
                text=text,
                check=check,
                cwd=cwd,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return CommandTimeoutResult(timeout or 0)


@dataclass
class ScanCacheEntry:
    """一次 audit/plan 结果的持久化载体。"""
    signature: str
    created_at: float
    report: dict[str, Any]


class ScanCache:
    """两层缓存：进程内 TargetScan + 跨进程 report 快照。

    第一性原理：scan_targets 的开销在 tree_stats 遍历；同签名复用结果即可省掉它。
    持久化层只缓存 report 的 dict（用 StorageReport.to_dict 生成），TTL 到期或
    显式 refresh/清理后失效。默认关闭，行为与拆分前完全一致。
    """

    def __init__(self, state_root: Path | None = None, ttl_seconds: int = 300) -> None:
        self._records: dict[str, TargetScan] = {}
        self.state_root = state_root
        self.ttl_seconds = ttl_seconds

    def get(self, target_id: str) -> TargetScan | None:
        return self._records.get(target_id)

    def store(self, scan: TargetScan) -> None:
        self._records[scan.target.target_id] = scan

    def invalidate(self, target_ids: Iterable[str]) -> None:
        for target_id in target_ids:
            self._records.pop(target_id, None)

    def invalidate_all(self) -> None:
        self._records.clear()
        self._drop_report_files()

    @staticmethod
    def signature(context: "StorageContext", mode: str = "audit") -> str:
        """只哈希影响 report 内容的字段；不含 dry_run/apply 之外的运行态。"""
        material = {
            "home": str(context.home),
            "root": str(context.root),
            "days_to_keep": context.days_to_keep,
            "include_system": context.include_system,
            "include_hidden_home": context.include_hidden_home,
            "profile": context.profile,
            "approved_targets": sorted(context.approved_targets),
            "mode": mode,
        }
        blob = json.dumps(material, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]

    def _report_path(self, signature: str) -> Path | None:
        if self.state_root is None:
            return None
        return self.state_root / f"scan-cache-{signature}.json"

    def load_report(self, signature: str) -> dict[str, Any] | None:
        path = self._report_path(signature)
        if path is None or not path.exists():
            return None
        age = time.time() - path.stat().st_mtime
        if age > self.ttl_seconds:
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        entry = payload.get("entry")
        if not isinstance(entry, dict) or entry.get("signature") != signature:
            return None
        report = entry.get("report")
        return report if isinstance(report, dict) else None

    def save_report(self, signature: str, report: dict[str, Any]) -> None:
        path = self._report_path(signature)
        if path is None:
            return
        entry = ScanCacheEntry(signature=signature, created_at=time.time(), report=report)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"entry": entry.__dict__}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def _drop_report_files(self) -> None:
        if self.state_root is None or not self.state_root.exists():
            return
        for path in self.state_root.glob("scan-cache-*.json"):
            try:
                path.unlink()
            except OSError:
                pass
