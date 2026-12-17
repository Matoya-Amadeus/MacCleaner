"""把内核能力装配成会话依赖（2026-10-18）。

`session.InteractiveSession` 只认"函数"，不认内核对象——这样测试能注入假实现，几秒跑完整条流程。
本模块就是**真实装配**的那一层，把这四件事接上：

    audit / plan / clean      → StorageManager（target 既有）
    uninstall_plan / apply    → uninstall 模块
    updates_check / apply     → updates 模块
    apps / history            → /Applications 扫一遍、读历史摘要

设计取舍（有意为之）：

- **列应用不算体积**：`_allocated_bytes` 要把 `.app` 整个走一遍，几十个应用会让列表页卡住；
  列表只给名字与 bundle-id，体积在"预览残留"那一页才算。
- **历史摘要读不到就返回空**：它是装饰性信息，不能因为文件缺失让落地页失败。
"""
from __future__ import annotations

import hashlib
import base64
import json
import os
import plistlib
import re
import shutil
import subprocess
import shlex
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import move_to_trash, _protected_session_reason, StorageContext, StorageManager
from .uninstall import apply_plan, build_plan, read_app_identity
from .updates import apply_updates, build_upgrade_plan, discover_updates

SKIP_APP_NAMES = {"Safari.app", "Notes.app"}   # 系统自带、通常不希望出现在卸载列表里


def _context(home: Path, root: Path, **overrides: Any) -> StorageContext:
    return StorageContext(home=home, root=root, **overrides)


APP_CATEGORY_LABELS: dict[str, str] = {
    "public.app-category.developer-tools": "开发工具",
    "public.app-category.productivity": "效率办公",
    "public.app-category.graphics-design": "设计与图像",
    "public.app-category.photography": "设计与图像",
    "public.app-category.video": "影音",
    "public.app-category.music": "影音",
    "public.app-category.entertainment": "影音",
    "public.app-category.games": "游戏",
    "public.app-category.social-networking": "社交与通讯",
    "public.app-category.news": "阅读资讯",
    "public.app-category.education": "教育",
    "public.app-category.finance": "财务",
    "public.app-category.business": "效率办公",
    "public.app-category.utilities": "系统工具",
    "public.app-category.reference": "阅读资讯",
    "public.app-category.medical": "其它",
    "public.app-category.weather": "其它",
}

# 展示顺序：用户最常清理的排在前面，"其它"垫底。
APP_CATEGORY_ORDER: tuple[str, ...] = (
    "浏览器", "开发工具", "社交与通讯", "效率办公", "设计与图像", "影音", "游戏", "阅读资讯", "系统工具", "其它",
)

_BROWSER_HINTS = ("safari", "chrome", "firefox", "edge", "brave", "arc", "opera", "vivaldi")


def app_category_label(raw: str, *, name: str = "", bundle_id: str = "") -> str:
    """把 `LSApplicationCategoryType` 映射成中文分类。

    为什么不用字母分组（2026-10-20 用户要求"按照分类，不要按照字母"）：
    A–Z 只能帮你找已知名字的应用，帮不了"我想看看有哪些开发工具占地方"。
    """
    key = str(raw or "").strip()
    label = APP_CATEGORY_LABELS.get(key, "")
    haystack = f"{name} {bundle_id}".lower()
    if any(hint in haystack for hint in _BROWSER_HINTS):
        return "浏览器"
    return label or "其它"

def list_applications(
    *, home: Path | None = None, limit: int = 500, with_sizes: bool = False
) -> list[dict[str, Any]]:
    """列出用户级应用目录里的 `.app`。

    **默认不算体积**（2026-10-19 实测：50 个 app 用 `du -sk` 要 6.3s、用 `_allocated_bytes` 要 12.3s，
    共 32 GiB；用户看到的就是"正在读取应用列表"卡住）。体积在**点开某个应用**时再算——
    单个应用实测 0.1–0.5s，而且那时才真的有用。

    `limit` 默认 500：原来 60，应用多的机器会**静默截断**（Updraft 本机 122 个），
    表现为"列表少了一半"而没有任何提示（2026-10-23 修）。
    """
    home_path = Path(home) if home is not None else Path.home()
    apps: list[dict[str, Any]] = []
    for base in (Path("/Applications"), home_path / "Applications"):
        if not base.is_dir():
            continue
        try:
            entries = sorted(base.glob("*.app"))
        except OSError:
            continue
        for path in entries:
            if path.name in SKIP_APP_NAMES:
                continue
            identity = read_app_identity(path)
            apps.append(
                {
                    "name": identity.get("name") or path.stem,
                    "bundle_id": identity.get("bundle_id", ""),
                    "path": str(path),
                    "source": "system" if base == Path("/Applications") else "user",
                    "category": app_category_label(
                        identity.get("category", ""),
                        name=str(identity.get("name") or ""),
                        bundle_id=str(identity.get("bundle_id") or ""),
                    ),
                }
            )
            if len(apps) >= limit:
                return _with_sizes(apps) if with_sizes else apps
    return _with_sizes(apps) if with_sizes else apps


def _with_sizes(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用一次 `du -sk` 批量补体积。

    为什么不在 Python 里逐个数：`.app` 动辄几 GB、几十万个小文件，逐个 `os.walk` 会让列表页卡住；
    `du` 是系统实现、一次调用就够。`du` 失败就留空——页面会显示"—"而不是假的 0。
    """
    if not apps:
        return apps
    try:
        completed = subprocess.run(
            ["/usr/bin/du", "-sk", *[str(app["path"]) for app in apps]],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return apps
    sizes: dict[str, int] = {}
    for line in (completed.stdout or "").splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].strip().isdigit():
            sizes[parts[1]] = int(parts[0]) * 1024
    for app in apps:
        app["allocated_bytes"] = sizes.get(str(app["path"]), 0)
    return apps


def history_summary(*, state_root: Path | None = None) -> dict[str, Any]:
    """落地页的"上次清理"摘要；读不到就返回空（装饰性信息不该拖垮页面）。"""
    root = Path(state_root) if state_root is not None else Path.home() / ".maccleaner" / "state"
    path = root / "history.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "total_runs": int(data.get("total_runs") or 0),
        "total_freed_bytes": int(data.get("total_freed_bytes") or 0),
    }


def history_report(
    *, home: Path, state_root: Path | None = None, limit: int = 20
) -> dict[str, Any]:
    """最近的清理回执（只读）。

    为什么读回执而不是另写 `history.json`：回执是**执行时**就落盘的证据，
    再造一份计数状态就有两个真相源，迟早对不上（`history.json` 现在根本没人写）。

    回执目录有两处：状态目录下的 `receipts/`，以及内核默认的 `~/.mac-storage-manager/receipts/`。
    """
    home = Path(home)
    directories = [home / ".mac-storage-manager" / "receipts"]
    if state_root is not None:
        directories.insert(0, Path(state_root) / "receipts")

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in directory.glob("cleanup-receipt-*.json"):
            if path.name in seen:
                continue
            seen.add(path.name)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            items = [item for item in (data.get("plan_items") or []) if isinstance(item, dict)]
            cleaned = [item for item in items if str(item.get("status")) == "cleaned"]
            entries.append(
                {
                    "created_at": str(data.get("created_at") or ""),
                    "mode": str(data.get("mode") or ""),
                    "dry_run": bool(data.get("dry_run")),
                    "items": len(cleaned),
                    "bytes": int(data.get("actual_reclaimed_bytes") or 0),
                    "estimated": int(data.get("estimated_reclaimed_bytes") or 0),
                    "file": str(path),
                }
            )

    entries.sort(key=lambda item: item["created_at"], reverse=True)
    kept = entries[: max(1, limit)]
    return {
        "entries": kept,
        "runs": len(entries),
        "total_bytes": sum(int(item["bytes"]) for item in kept),
        "total_items": sum(int(item["items"]) for item in kept),
    }


SCAN_CACHE_SECONDS = 300


# 扫描缓存的结构版本：新增/删除清理目标时必须 +1，否则旧缓存里根本没有新目标
# （2026-10-20 实测：加了 browser-caches 后，缓存仍返回旧报告，页面上永远看不到浏览器组）。
SCAN_CACHE_VERSION = 3


def _cache_path(state_root: Path) -> Path:
    return state_root / "scan-cache.json"


def _watched_paths(report: dict[str, Any]) -> list[str]:
    """把报告里出现的目标路径当作"变化信号"。

    缓存必须能自己判断"过期"，而判断依据只能来自上次扫描看到的路径——
    所以把路径连同结果一起存，下次先 stat 这些路径的 mtime。
    """
    paths: list[str] = []
    for item in report.get("plan_items") or []:
        for raw in item.get("paths") or []:
            if isinstance(raw, str) and raw:
                paths.append(raw)
    return sorted(set(paths))


def _signature(paths: list[str], home: Path) -> str:
    """把 `~/...` 按**本次扫描的 home** 展开后再取 mtime。

    踩过的坑：用 `os.path.expanduser` 会展开成真实家目录，于是临时 home 的缓存永远"有效"——
    路径变了也不重扫（用例当场抓到）。
    """
    parts: list[str] = []
    for raw in paths:
        if raw.startswith("~/"):
            candidate = home / raw[2:]
        else:
            candidate = Path(os.path.expanduser(raw))
        try:
            stamp = int(candidate.stat().st_mtime)
        except OSError:
            stamp = -1
        parts.append(f"{raw}:{stamp}")
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def scan_report(
    *,
    home: Path,
    root: Path,
    state_root: Path,
    force: bool = False,
    ttl_seconds: int = SCAN_CACHE_SECONDS,
) -> dict[str, Any]:
    """带磁盘缓存的扫描。

    为什么要缓存：全盘扫描实测 **24.7s**（`~/Downloads` 5.5 GiB 占大头）。用户点两次就要等两次。
    但缓存必须诚实：**TTL 到期或目标路径 mtime 变化就重扫**，并把"这份数据是什么时候扫的"带回给页面，
    页面上明写时间、且【重新扫描】永远强制重扫。
    """
    cache_file = _cache_path(state_root)
    disabled = os.environ.get("MACCLEANER_SCAN_CACHE", "1") == "0"
    if not disabled and not force:
        try:
            entry = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            entry = None
        if isinstance(entry, dict):
            age = time.time() - float(entry.get("scanned_at") or 0)
            paths = entry.get("paths") or []
            if (
                age <= ttl_seconds
                and int(entry.get("version") or 0) == SCAN_CACHE_VERSION
                and _signature(paths, home) == entry.get("signature")
            ):
                report = entry.get("report") or {}
                if isinstance(report, dict):
                    return {**report, "scan_cached_at": float(entry.get("scanned_at") or 0)}

    # 扫描会遍历整个主目录；系统调用可能被信号打断（实测 `InterruptedError: [Errno 4]`，
    # 发生在 `rglob` 里），一次重试就能过去——总比让用户看到"出错了，可以重试"要好。
    last_error: BaseException | None = None
    report: dict[str, Any] = {}
    for attempt in range(2):
        try:
            report = StorageManager(StorageContext(home=home, root=root)).audit().to_dict()
            break
        except InterruptedError as exc:      # noqa: PERF203 - 只重试一次
            last_error = exc
            if attempt == 1:
                raise
    if last_error is not None and not report:
        raise last_error
    if not disabled:
        entry = {
            "scanned_at": time.time(),
            "paths": _watched_paths(report),
            "signature": _signature(_watched_paths(report), home),
            "version": SCAN_CACHE_VERSION,
            "report": report,
        }
        try:
            state_root.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_file)
        except OSError:
            pass
    return {**report, "scan_cached_at": 0.0}



def _open_app(path: str) -> None:
    """打开某个应用（让它的更新器自己在后台检查更新）。

    **不能写 `open -a <路径>`**：`-a` 是按**应用名**在 LaunchServices 里查，
    传完整路径（尤其含中文名）查不到，系统就弹出"选择打开方式"面板
    （2026-10-23 用户截图：同花顺.app — 打开，让你选程序）。
    正确用法是 `open <路径>`。
    """
    subprocess.run(["/usr/bin/open", path], check=False, timeout=15)


def _open_app_store() -> None:
    """打开 App Store 的"更新"页。

    App Store 应用必须由 storeagent 用你的 Apple ID 下载安装，命令行绕不开登录；
    所以"mas 用不了"时的正确兜底是**把更新页打开**，让系统自己完成。
    """
    subprocess.run(["/usr/bin/open", "macappstore://showUpdatesPage"], check=False, timeout=10)


def _reveal(path: str) -> None:
    """在 Finder 中选中该路径，并把 Finder 带到前台。

    只做 `open -R` 时，实测在某些上下文里 Finder 只在后台打开（前台仍是别的 app），
    用户看到的就是"点了没反应"（2026-10-19 反馈）。补一次 `open -a Finder` 激活；
    两条都是 `open`，不需要辅助功能/自动化授权（AppleScript 才需要）。
    """
    subprocess.run(["/usr/bin/open", "-R", path], check=False, timeout=10)
    subprocess.run(["/usr/bin/open", "-a", "Finder"], check=False, timeout=10)


def _open_trash(home: Path) -> None:
    """在 Finder 里打开废纸篓（扫描 home 下的 .Trash，没有就开用户的）。"""
    candidate = Path(home) / ".Trash"
    target = candidate if candidate.is_dir() else Path.home() / ".Trash"
    subprocess.run(["/usr/bin/open", str(target)], check=False)

DISK_SECTIONS: tuple[str, ...] = (
    "Desktop",
    "Documents",
    "Downloads",
    "Movies",
    "Music",
    "Pictures",
    "Library/Caches",
)


def _du_sizes(paths: list[Path], *, timeout: float = 8.0) -> dict[str, int]:
    """一次 `du -sk` 批量取体积；超时就用已经拿到的部分（不让页面卡住）。

    逐个 `os.walk` 在 Downloads/Pictures 这种目录上会卡十几秒（2026-10-19 实测），
    而 `du` 是系统实现；超时时 `TimeoutExpired.stdout` 里仍有已完成行。
    """
    existing = [str(path) for path in paths if path.exists()]
    if not existing:
        return {}
    argv = ["/usr/bin/du", "-sk", *existing]
    stdout = ""
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        stdout = completed.stdout or ""
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return {}
    sizes: dict[str, int] = {}
    for line in stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].strip().isdigit():
            sizes[parts[1]] = int(parts[0]) * 1024
    return sizes


def _landing_history(home: Path, state_root: Path | None) -> dict[str, Any]:
    """落地页摘要：次数 + 释放量 + 最近一次时间（都从回执算）。"""
    report = history_report(home=home, state_root=state_root)
    entries = report.get("entries") or []
    last = entries[0] if entries else {}
    return {
        "total_runs": int(report.get("runs", 0) or 0),
        "total_freed_bytes": int(report.get("total_bytes", 0) or 0),
        "last_run": str(last.get("created_at") or ""),
        "last_items": int(last.get("items", 0) or 0),
        "last_bytes": int(last.get("bytes", 0) or last.get("estimated", 0) or 0),
    }


def _app_dirs(home: Path, *, system: bool = True) -> list[Path]:
    dirs = [Path(home) / "Applications"]
    if system:
        dirs.insert(0, Path("/Applications"))
    return dirs


def sparkle_apps(home: Path, *, limit: int = 40, system: bool = True) -> list[dict[str, Any]]:
    """列出**自带 Sparkle 更新器**的应用（只读，读 Info.plist / Frameworks）。

    为什么值得单独识别（2026-10-19 用户要求"先走应用自带更新，不行再去 App Store"）：
    Sparkle 应用可以在应用内自更新，**不需要 App Store 登录、也不受系统代理影响**
    （它用自己的网络请求）；只有没有 Sparkle 的才必须走 App Store。
    判定依据两条：`Info.plist` 里的 `SUFeedURL`，或 `Contents/Frameworks/Sparkle.framework`。
    """
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for directory in _app_dirs(home, system=system):
        if not directory.is_dir():
            continue
        try:
            entries = sorted(directory.glob("*.app"), key=lambda item: item.name.lower())
        except OSError:
            continue
        for app in entries:
            if app.name in seen:
                continue
            info = app / "Contents" / "Info.plist"
            data: dict[str, Any] = {}
            try:
                with info.open("rb") as handle:
                    data = plistlib.load(handle)
            except Exception:  # noqa: BLE001 - 坏 plist 只跳过这个应用
                data = {}
            framework = app / "Contents" / "Frameworks" / "Sparkle.framework"
            has_sparkle = bool(data.get("SUFeedURL")) or framework.exists()
            if not has_sparkle:
                continue
            seen.add(app.name)
            found.append(
                {
                    "name": str(data.get("CFBundleName") or app.stem),
                    "bundle_id": str(data.get("CFBundleIdentifier") or ""),
                    "version": str(data.get("CFBundleShortVersionString") or ""),
                    # 构建号：Sparkle 判定"谁更新"的权威值（营销版本可能相同而构建号不同）。
                    "build": str(data.get("CFBundleVersion") or ""),
                    "path": str(app),
                    "feed": str(data.get("SUFeedURL") or ""),
                }
            )
            if len(found) >= limit:
                return found
    return found


def disk_report(*, home: Path) -> dict[str, Any]:
    """磁盘概览：整体容量 + 常用目录体积（只读）。"""
    import shutil as _shutil

    usage = _shutil.disk_usage(str(home))
    paths = [Path(home) / name for name in DISK_SECTIONS]
    sizes = _du_sizes(paths)
    sections = [
        {
            "name": name,
            "path": str(Path(home) / name),
            "bytes": sizes.get(str(Path(home) / name), 0),
        }
        for name in DISK_SECTIONS
    ]
    sections.sort(key=lambda item: -int(item["bytes"]))
    return {
        "total": int(usage.total),
        "used": int(usage.used),
        "free": int(usage.free),
        "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        "sections": sections,
    }


def _memory_bytes() -> tuple[int, int]:
    """(总量, 已用) 字节。用 `sysctl hw.memsize` + `vm_stat`，不依赖 psutil。"""
    total = 0
    try:
        total = int(
            subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
            .stdout.strip() or 0
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        total = 0
    used = 0
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5).stdout
        page = 4096
        stats: dict[str, int] = {}
        for line in out.splitlines():
            if "page size of" in line:
                digits = "".join(ch for ch in line if ch.isdigit())
                page = int(digits) if digits else page
                continue
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            number = value.strip().rstrip(".").replace(".", "")
            if number.isdigit():
                stats[key.strip()] = int(number)
        # 已用 ≈ 活跃 + 有线 + 压缩（够用了；精确口径要 host_statistics64）
        active = stats.get("Pages active", 0)
        wired = stats.get("Pages wired down", 0)
        compressed = stats.get("Pages occupied by compressor", 0)
        used = (active + wired + compressed) * page
    except (OSError, subprocess.SubprocessError, ValueError):
        used = 0
    return total, used


# 反向扫描的目录：只查"用户域里按 bundle id 命名"的位置。
# 刻意不含 `~/Library/Application Support`（很多目录是产品名而不是 bundle id，误报率高）。
ORPHAN_DIRS = (
    "Library/Caches",
    "Library/Preferences",
    "Library/Logs",
    "Library/Containers",
    "Library/HTTPStorages",
    "Library/WebKit",
    "Library/Saved Application State",
)

# 看起来像 bundle id：至少两段、只含字母数字与 . _ -
BUNDLE_LIKE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+$")

# 这些前缀不猜：苹果系统组件删了会出问题，也不该由第三方工具判定。
ORPHAN_SKIP_PREFIXES = ("com.apple.", "group.com.apple.", "system.", "org.swift.", "com.apple")


LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
LS_BUNDLE_ID = re.compile(r"^bundle id:\s+(?P<id>\S+)")


LAUNCHSERVICES_CACHE_SECONDS = 600


def launchservices_bundle_ids(
    *, timeout: float = 8.0, cache_path: Path | None = None, ttl: int = LAUNCHSERVICES_CACHE_SECONDS
) -> set[str]:
    """从 LaunchServices 注册表抓**所有已注册** app 的 bundle id。

    为什么需要它（2026-10-20 实测）：只扫 `/Applications`、`~/Applications` 会把
    装在别处的应用误判成"已卸载"——本机 `com.epicgames.UnrealEditor` 装在
    `~/Workspace/UEProject/UE_8/...`，于是它 267 MB 的缓存被错误地报成"孤儿"。
    宁可多花 4 秒，也不能让用户删掉在用应用的数据。
    """
    # 缓存：`lsregister -dump` 实测 4.3 秒，第二次进页不该再等。
    if cache_path is not None:
        try:
            entry = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            entry = None
        if isinstance(entry, dict):
            age = time.time() - float(entry.get("at") or 0)
            ids = entry.get("ids")
            if 0 <= age <= ttl and isinstance(ids, list):
                return {str(item) for item in ids}

    try:
        completed = subprocess.run(
            [LSREGISTER, "-dump"], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    ids: set[str] = set()
    for line in (completed.stdout or "").splitlines():
        match = LS_BUNDLE_ID.match(line)
        if match:
            ids.add(match.group("id"))

    if cache_path is not None:
        try:
            Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(cache_path).with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": time.time(), "ids": sorted(ids)}), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return ids


def installed_bundle_ids(
    home: Path, *, system: bool = True, cache_path: Path | None = None
) -> dict[str, str]:
    """已安装应用的 `bundle_id → 名字`（只读 Info.plist）。

    扫三个位置：`/Applications`、`/System/Applications`、`~/Applications`。
    """
    found: dict[str, str] = {}
    bases = [Path(home) / "Applications"]
    if system:
        bases = [Path("/Applications"), Path("/System/Applications"), *bases]
    for base in bases:
        if not base.is_dir():
            continue
        try:
            entries = list(base.glob("*.app"))
        except OSError:
            continue
        for app in entries:
            try:
                with (app / "Contents" / "Info.plist").open("rb") as handle:
                    data = plistlib.load(handle)
            except Exception:  # noqa: BLE001 - 坏 plist 跳过
                continue
            bundle_id = str(data.get("CFBundleIdentifier") or "").strip()
            if bundle_id:
                found[bundle_id] = str(data.get("CFBundleName") or app.stem)

    if system:
        # `/Users/Shared` 是不少大型软件（Epic、部分驱动）的默认位置。
        shared = Path("/Users/Shared")
        if shared.is_dir():
            try:
                for app in shared.glob("**/*.app"):
                    try:
                        with (app / "Contents" / "Info.plist").open("rb") as handle:
                            data = plistlib.load(handle)
                    except Exception:  # noqa: BLE001
                        continue
                    bundle_id = str(data.get("CFBundleIdentifier") or "").strip()
                    if bundle_id:
                        found.setdefault(bundle_id, str(data.get("CFBundleName") or app.stem))
            except OSError:
                pass
        # LaunchServices 覆盖"装在任意位置但已注册"的应用。
        for bundle_id in launchservices_bundle_ids(cache_path=cache_path):
            found.setdefault(bundle_id, "")
    return found


def _vendor(name: str) -> str:
    """取 bundle id 的"厂商前缀"：`com.epicgames.UnrealEditor` → `com.epicgames`。"""
    parts = [part for part in str(name or "").split(".") if part]
    return ".".join(parts[:2]) if len(parts) >= 2 else str(name or "")


def _belongs_to_installed(name: str, installed: dict[str, str]) -> bool:
    """名字是否"属于某个已装应用"。

    双向前缀匹配：`com.demo.app.ShipIt` 属于 `com.demo.app`；
    `com.demo` 也可能是 `com.demo.helper` 的父级——两者都算"不是孤儿"，
    宁可漏报也不误报（误报会让用户删掉正在用的应用数据）。
    """
    vendor = _vendor(name)
    for bundle_id in installed:
        if name == bundle_id:
            return True
        if name.startswith(bundle_id + ".") or bundle_id.startswith(name + "."):
            return True
        # 同厂商还装着别的应用时，**按保守处理**：不让它进"孤儿"列表。
        # 实测例子：`com.epicgames.UnrealEditor` 的缓存对应的是 `UnrealEditorServices`（装在
        # ~/Workspace/UEProject/…），bundle id 与缓存目录名并不逐字相同，靠前缀匹配抓不到。
        # 宁可漏报，也不建议用户删掉在用应用的数据。
        if vendor and _vendor(bundle_id) == vendor:
            return True
    return False


def orphan_leftovers(
    home: Path,
    *,
    limit: int = 200,
    min_age_days: int = 7,
    system: bool = True,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """找出"应用已经不在，但残留还在"的项（只读）。

    判定条件（三条同时满足）：
    1. 名字看起来是 bundle id（`a.b` 形态），且在 `ORPHAN_DIRS` 里按该名字存在；
    2. 没有任何**已安装**应用的 bundle id 与它相同/互为前缀；
    3. 不是 `com.apple.*` 等系统前缀，也没命中受保护路径，且最后修改早于 `min_age_days`。

    这是 Pearcleaner 的"孤儿文件"能力的最小可信版本：**默认不勾、只在废纸篓里可恢复**。
    """
    home_path = Path(home)
    installed = installed_bundle_ids(home_path, system=system, cache_path=cache_path)
    candidates: list[Path] = []
    seen: set[str] = set()
    skipped_vendor = 0

    for relative in ORPHAN_DIRS:
        directory = home_path / relative
        if not directory.is_dir():
            continue
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            # 去掉常见后缀，还原成 bundle id 形态
            for suffix in (".plist", ".savedState", ".binarycookies", ".log"):
                if name.endswith(suffix):
                    name = name[: -len(suffix)]
            if not BUNDLE_LIKE.match(name):
                continue
            if name.startswith(ORPHAN_SKIP_PREFIXES):
                continue
            if _belongs_to_installed(name, installed):
                # 同厂商还装着别的应用时也走这里：单独计数，页面上要说明"排除了多少"。
                if not any(name == bundle_id or name.startswith(bundle_id + ".") or bundle_id.startswith(name + ".")
                           for bundle_id in installed):
                    skipped_vendor += 1
                continue
            if _protected_session_reason(entry):
                continue
            key = str(entry)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(entry)

    cutoff = time.time() - max(0, min_age_days) * 86400
    kept: list[Path] = []
    for entry in candidates:
        try:
            if entry.stat().st_mtime > cutoff:
                continue  # 最近还在被写：可能只是暂时没装，先不动
        except OSError:
            continue
        kept.append(entry)

    sizes = _du_sizes(kept, timeout=8.0)
    items = [
        {
            "name": entry.name,
            "path": str(entry),
            "bytes": int(sizes.get(str(entry), 0)),
            "modified": time.strftime("%Y-%m-%d", time.localtime(entry.stat().st_mtime))
            if entry.exists()
            else "",
        }
        for entry in kept
    ]
    items.sort(key=lambda item: -int(item["bytes"]))
    return {
        "items": items[:limit],
        "total": len(items),
        "bytes": sum(int(item["bytes"]) for item in items[:limit]),
        "installed": len(installed),
        "skipped_vendor": skipped_vendor,
    }


def orphans_clean(
    home: Path,
    paths: Sequence[str],
    *,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """把点名要清的孤儿残留移入废纸篓（可恢复）。

    只接受**当前扫描结果里出现过的路径**由会话侧校验；这里再做一次归属校验：
    必须以 `home` 为前缀，避免被当成任意文件删除器。
    """
    home_path = Path(home).resolve()
    moved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    total_bytes = 0
    for index, raw in enumerate(paths):
        if should_stop is not None and should_stop():
            # 之前这里只交 moved/failed，**没交 remaining**——界面于是显示"还剩 0 项"，
            # 而磁盘上还有几百个目录没动（2026-10-23 验收实测：moved=26、left=274、remaining=0）。
            return {
                "status": "cancelled",
                "cancelled": True,
                "moved": moved,
                "failed": failed,
                "bytes": total_bytes,
                "count": len(moved),
                "remaining": [str(item) for item in paths[index:]],
            }
        target = Path(str(raw)).expanduser()
        try:
            resolved = target.resolve()
        except OSError:
            failed.append({"path": str(raw), "reason": "unresolvable"})
            continue
        if home_path not in resolved.parents:
            failed.append({"path": str(raw), "reason": "outside home"})
            continue
        if not resolved.exists():
            failed.append({"path": str(raw), "reason": "missing"})
            continue
        size = int(_du_sizes([resolved], timeout=5).get(str(resolved), 0))
        try:
            destination = move_to_trash(resolved, home_path)
        except OSError as exc:
            failed.append({"path": str(raw), "reason": str(exc)[:80]})
            continue
        total_bytes += size
        moved.append({"path": str(resolved), "to": str(destination), "bytes": size})
    return {"moved": moved, "failed": failed, "count": len(moved), "bytes": total_bytes}


def system_report(limit: int = 6) -> dict[str, Any]:
    """系统快照：负载 / 内存 / 磁盘 / CPU 核数 / 累计平均 CPU 前 N 个进程（只读）。

    `limit` 只控制 `processes[]` 的条数（默认 6，保持旧行为），不改任何字段语义；
    界面与 `system` 命令的 `limit` 参数可把它调到 1–20。
    电池与节流用 `pmset` / `ioreg`（**免 sudo**，实测 0.04s）；
    **风扇转速不做**：那是 SMC 私有接口，第三方工具读它要额外权限，值也不稳定。
    """
    import shutil as _shutil

    load1 = load5 = load15 = 0.0
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        pass
    mem_total, mem_used = _memory_bytes()
    disk = _shutil.disk_usage(str(Path.home()))
    processes: list[dict[str, Any]] = []
    try:
        out = subprocess.run(
            ["/bin/ps", "-A", "-o", "%cpu=,rss=,comm=", "-r"],
            capture_output=True, text=True, timeout=6,
        ).stdout
        for line in out.splitlines()[:max(1, min(int(limit), 20))]:
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].replace(".", "", 1).isdigit():
                processes.append(
                    {"cpu": float(parts[0]), "rss": int(parts[1]) * 1024,
                     "name": parts[2].rsplit("/", 1)[-1][:40]}
                )
    except (OSError, subprocess.SubprocessError, ValueError):
        processes = []
    def _run_text(argv: list[str], timeout: float = 5.0) -> str:
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    power = parse_pmset_batt(_run_text(["/usr/bin/pmset", "-g", "batt"]))
    battery = parse_battery_ioreg(_run_text(["/usr/sbin/ioreg", "-rn", "AppleSmartBattery"]))
    thermal = parse_thermal(_run_text(["/usr/bin/pmset", "-g", "therm"]))

    return {
        "power": {**power, **battery},
        "thermal": thermal,
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "cpu_count": os.cpu_count() or 0,
        "memory_total": mem_total,
        "memory_used": mem_used,
        "disk_total": int(disk.total),
        "disk_used": int(disk.used),
        "processes": processes,
    }


PMSET_BATT = re.compile(
    r"(?P<percent>\d+)%;\s*(?P<state>[a-z ]+?);\s*(?:(?P<remaining>[\d:]+) remaining)?"
)


def parse_pmset_batt(text: str) -> dict[str, Any]:
    """`pmset -g batt` 的两行输出 → 电量/状态/剩余。"""
    source = ""
    for line in (text or "").splitlines():
        if "drawing from" in line:
            source = "电池" if "'Battery" in line else ("电源" if "'AC" in line else "")
            break
    data: dict[str, Any] = {"source": source, "percent": None, "state": "", "remaining": ""}
    match = PMSET_BATT.search(text or "")
    if match:
        data["percent"] = int(match.group("percent"))
        data["state"] = (match.group("state") or "").strip()
        data["remaining"] = (match.group("remaining") or "").strip()
    return data


IOREG_INT = re.compile(r'"(?P<key>CycleCount|MaxCapacity|DesignCapacity)"\s*=\s*(?P<value>\d+)')


def parse_battery_ioreg(text: str) -> dict[str, Any]:
    """从 `ioreg -rn AppleSmartBattery` 取循环次数与健康度。

    健康度用 `BatteryData.FullChargeCapacity / DesignCapacity`：本机实测
    `MaxCapacity=100` 只是百分比，拿它算健康度会永远得到 100%。
    """
    values: dict[str, int] = {}
    for match in IOREG_INT.finditer(text or ""):
        values[match.group("key")] = int(match.group("value"))
    full = re.search(r'"FullChargeCapacity"=(\d+)', text or "")
    design = values.get("DesignCapacity") or 0
    full_capacity = int(full.group(1)) if full else 0
    health = round(full_capacity / design * 100) if design and full_capacity else None
    return {
        "cycles": values.get("CycleCount"),
        "health_percent": health,
        "design_mah": design or None,
        "full_mah": full_capacity or None,
    }


THERM_INT = re.compile(r"(?P<key>CPU_Speed_Limit|CPU_Scheduler_Limit)\s*=\s*(?P<value>\d+)")


def parse_thermal(text: str) -> dict[str, Any]:
    """`pmset -g therm`：有节流时才有 CPU_Speed_Limit；没有就是"未触发"。"""
    values = {m.group("key"): int(m.group("value")) for m in THERM_INT.finditer(text or "")}
    limit = values.get("CPU_Speed_Limit")
    return {
        "speed_limit": limit,
        "scheduler_limit": values.get("CPU_Scheduler_Limit"),
        "throttled": bool(limit is not None and limit < 100),
    }


# ---- 只读性能诊断（system.detail） ----
# 与 `system` 严格分开：那边 `processes[].cpu` 是 `ps %cpu` 的累计/衰减均值，
# 这里是 `top -l 2 -s 1` 第二次采样的瞬时值。按 docs/core-protocol.md 的兼容策略，
# 改语义必须新增命令，绝不重定义旧字段。
DIAGNOSTIC_TIMEOUT = 6.0


def _diagnostic_run(argv: list[str], timeout: float = DIAGNOSTIC_TIMEOUT) -> str:
    """跑一条只读命令；失败/超时一律返回空串，诊断本身不能把界面卡住。"""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_top_instant(text: str, limit: int = 20) -> list[dict[str, Any]]:
    """取 `top -l 2 -s 1 -stats pid,cpu,command` 的**最后一个**采样块。

    第一块是自开机以来的累计值（会随时间衰减），不是瞬时值，必须丢掉。
    """
    chunks = re.split(r"(?m)^CPU usage:", text or "")
    if len(chunks) < 2:
        return []
    rows: list[dict[str, Any]] = []
    for line in chunks[-1].splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        try:
            cpu = float(parts[1].rstrip("+-"))
        except ValueError:
            continue
        rows.append({"pid": int(parts[0]), "cpu_instant": cpu,
                     "name": parts[2].strip()[:60]})
    rows.sort(key=lambda item: item["cpu_instant"], reverse=True)
    return rows[:limit]


def parse_ps_lifetime(text: str) -> dict[int, dict[str, Any]]:
    """`ps -A -o pid=,%cpu=,rss=,comm=` → pid 索引的累计均值与常驻内存。"""
    out: dict[int, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4 or not parts[0].isdigit():
            continue
        try:
            out[int(parts[0])] = {
                "cpu_lifetime": float(parts[1]),
                "rss": int(parts[2]) * 1024,
                "name": parts[3].rsplit("/", 1)[-1][:60],
            }
        except ValueError:
            continue
    return out


VM_STAT_KEYS = {
    "Pages free": "free_bytes",
    "Pages active": "active_bytes",
    "Pages inactive": "inactive_bytes",
    "Pages speculative": "speculative_bytes",
    "Pages wired down": "wired_bytes",
    "Pages purgeable": "purgeable_bytes",
    "Pages stored in compressor": "compressor_pages",
    "Pageins": "pageins",
    "Pageouts": "pageouts",
    "Swapins": "swapins",
    "Swapouts": "swapouts",
}


def parse_vm_stat(text: str) -> dict[str, Any]:
    """`vm_stat` 全量明细；页为单位的值乘 page_size 换成字节。"""
    page = 4096
    match = re.search(r"page size of\s+(\d+)\s+bytes", text or "")
    if match:
        page = int(match.group(1))
    raw: dict[str, int] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        number = value.strip().rstrip(".").replace(".", "").replace(",", "")
        if number.isdigit():
            raw[key.strip().strip('"')] = int(number)
    out: dict[str, Any] = {"page_size": page}
    for label, name in VM_STAT_KEYS.items():
        value = raw.get(label, 0)
        out[name] = value * page if name.endswith("_bytes") else value
    return out


SWAP_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def parse_swapusage(text: str) -> dict[str, Any]:
    """`sysctl vm.swapusage` 的 total/used/free → 字节。"""
    out: dict[str, Any] = {}
    for name in ("total", "used", "free"):
        match = re.search(rf"{name}\s*=\s*([\d.]+)\s*([KMGT]?)", text or "")
        if match:
            out[f"swap_{name}_bytes"] = int(float(match.group(1)) * SWAP_UNITS.get(match.group(2), 1))
    return out


def parse_memory_pressure(text: str) -> dict[str, Any]:
    match = re.search(r"free percentage:\s*(\d+)\s*%", text or "")
    return {"free_percentage": int(match.group(1)) if match else None}


def parse_diskutil_info(text: str) -> dict[str, Any]:
    """只取健康与容量，不取序列号/卷名以外的标识信息。"""
    out: dict[str, Any] = {"smart_status": None, "solid_state": None,
                           "container_total_bytes": None, "container_free_bytes": None}
    for line in (text or "").splitlines():
        stripped = line.strip()
        for label, key in (("SMART Status", "smart_status"), ("Solid State", "solid_state")):
            if stripped.startswith(label + ":"):
                out[key] = stripped.split(":", 1)[1].strip() or None
        for label, key in (("Container Total Space", "container_total_bytes"),
                           ("Container Free Space", "container_free_bytes")):
            if stripped.startswith(label + ":"):
                match = re.search(r"\((\d+) Bytes\)", stripped)
                if match:
                    out[key] = int(match.group(1))
    return out


def parse_hardware(text: str, os_version: str = "", os_build: str = "") -> dict[str, Any]:
    """`system_profiler SPHardwareDataType`；刻意不读序列号与硬件 UUID。"""
    def grab(label: str) -> str:
        match = re.search(rf"^\s*{re.escape(label)}:\s*(.+)$", text or "", re.M)
        return match.group(1).strip() if match else ""

    cores = grab("Total Number of Cores")
    return {
        "model_name": grab("Model Name"),
        "model_identifier": grab("Model Identifier"),
        "chip": grab("Chip"),
        "cores": cores,
        "memory": grab("Memory"),
        "os_version": os_version.strip(),
        "os_build": os_build.strip(),
    }


def parse_displays(text: str) -> list[dict[str, Any]]:
    """`system_profiler SPDisplaysDataType` → 每块屏一条；第二块屏没有 Display Type。"""
    displays: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def flush() -> None:
        if current:
            displays.append(dict(current))
            current.clear()

    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Display Type:"):
            if current.get("resolution"):
                flush()
            current["type"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Resolution:"):
            if current.get("resolution"):
                flush()
            current["resolution"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("UI Looks like:"):
            current["looks_like"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Main Display:"):
            current["main"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Mirror:"):
            current["mirror"] = stripped.split(":", 1)[1].strip()
    flush()
    return displays


def parse_btm(text: str, limit: int = 60) -> dict[str, Any]:
    """`sfltool dumpbtm` → 已启用的后台项名字与数量。"""
    enabled: list[str] = []
    disallowed: list[str] = []
    name = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:"):
            name = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Disposition:") and name:
            if "[enabled" in stripped:
                (disallowed if "disallowed" in stripped else enabled).append(name)
            name = ""
    return {"available": bool(text and text.strip()),
            "enabled_count": len(enabled) + len(disallowed),
            "enabled_names": enabled[:limit], "disallowed_names": disallowed[:limit]}


def parse_boot_timeline(boot_text: str, powerd_text: str) -> dict[str, Any]:
    """内核启动时刻 → powerd 起来，给开机慢一个可复现的间接量化。"""
    from datetime import datetime

    out: dict[str, Any] = {"boot_epoch": None, "boot_time": "",
                           "powerd_started": "", "boot_to_powerd_seconds": None}
    match = re.search(r"sec\s*=\s*(\d+)", boot_text or "")
    epoch = int(match.group(1)) if match else None
    time_match = re.search(r"\}\s+(.+)$", boot_text or "", re.M)
    if epoch is not None:
        out["boot_epoch"] = epoch
        out["boot_time"] = (time_match.group(1).strip() if time_match
                            else datetime.fromtimestamp(epoch).isoformat(timespec="seconds"))
    starts = re.findall(
        r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4}).*?powerd process is started",
        powerd_text or "", re.M,
    )
    if epoch is not None and starts:
        out["powerd_started"] = starts[-1]
        try:
            powerd_epoch = datetime.strptime(starts[-1], "%Y-%m-%d %H:%M:%S %z").timestamp()
            out["boot_to_powerd_seconds"] = round(powerd_epoch - epoch)
        except ValueError:
            pass
    return out


def parse_launchctl_list(text: str, limit: int = 60) -> dict[str, Any]:
    """`launchctl list` → 第三方 label（`com.apple.*` 与临时 application.* 不算后台项）。"""
    labels: list[str] = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        label = parts[2].strip()
        if label.startswith(("com.apple.", "application.")):
            continue
        labels.append(label)
    return {"available": bool(text and text.strip()),
            "count": len(labels), "labels": labels[:limit]}


def parse_mdutil_sa(text: str) -> dict[str, Any]:
    """`mdutil -sa` → 每个卷的索引状态。"""
    volumes: list[dict[str, str]] = []
    current = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("/"):
            current = stripped.rstrip(":")
        elif current:
            volumes.append({"volume": current, "status": stripped})
            current = ""
    return {"volumes": volumes}


def parse_snapshots(text: str, limit: int = 20) -> list[str]:
    return [line.strip() for line in (text or "").splitlines()
            if line.strip().startswith("com.apple.")][:limit]


def _startup_plists() -> dict[str, Any]:
    """只读列出 LaunchAgents/LaunchDaemons 的 RunAtLoad 与周期任务。"""
    roots = (
        ("user_agents", Path.home() / "Library" / "LaunchAgents"),
        ("local_agents", Path("/Library/LaunchAgents")),
        ("local_daemons", Path("/Library/LaunchDaemons")),
    )
    result: dict[str, Any] = {"labels": [], "run_at_load": [], "periodic": []}
    for _scope, root in roots:
        try:
            paths = sorted(root.glob("*.plist"))
        except OSError:
            continue
        for path in paths:
            label = path.stem
            result["labels"].append(label)
            try:
                with path.open("rb") as handle:
                    data = plistlib.load(handle)
            except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
                continue
            if data.get("RunAtLoad") is True:
                result["run_at_load"].append(label)
            interval = data.get("StartInterval")
            if isinstance(interval, (int, float)) and interval > 0:
                result["periodic"].append({"label": label, "interval_seconds": int(interval)})
    return result


DIAGNOSTIC_LIMITATIONS = [
    "按电源键到桌面可用的耗时无法自动测量：unified log 里没有可过滤的 loginwindow 事件，需要人工秒表；boot_to_powerd_seconds 只是间接量。",
    "输入延迟本身没有直接采样，WindowServer 的瞬时 CPU 只是间接信号。",
    "BTM 里的 QuickLook / mdimporter 扩展是索引与缩略图插件，不是开机自启项，不能据此判断开机慢。",
    "瞬时 CPU 是约 1 秒窗口的采样，不能代表长期趋势；进程名可能被 top 截断。",
    "不读取浏览器会话、凭据、进程命令行参数，也不做性能优化或状态修改。",
]


DIAGNOSTIC_COMMANDS: dict[str, tuple[list[str], float]] = {
    "top": (["/usr/bin/top", "-l", "2", "-s", "1", "-o", "cpu", "-n", "20",
             "-stats", "pid,cpu,command"], 12.0),
    "ps": (["/bin/ps", "-A", "-o", "pid=,%cpu=,rss=,comm="], 8.0),
    "vm_stat": (["/usr/bin/vm_stat"], 8.0),
    "swap": (["/usr/sbin/sysctl", "vm.swapusage"], 8.0),
    "pressure": (["/usr/bin/memory_pressure"], 8.0),
    "therm": (["/usr/bin/pmset", "-g", "therm"], 8.0),
    "batt": (["/usr/bin/pmset", "-g", "batt"], 8.0),
    "ioreg": (["/usr/sbin/ioreg", "-rn", "AppleSmartBattery"], 8.0),
    "hardware": (["/usr/sbin/system_profiler", "SPHardwareDataType"], 12.0),
    "version": (["/usr/bin/sw_vers", "-productVersion"], 8.0),
    "build": (["/usr/bin/sw_vers", "-buildVersion"], 8.0),
    "displays": (["/usr/sbin/system_profiler", "SPDisplaysDataType"], 12.0),
    "diskutil": (["/usr/sbin/diskutil", "info", "/"], 8.0),
    "snapshots": (["/usr/bin/tmutil", "listlocalsnapshots", "/"], 8.0),
    "boottime": (["/usr/sbin/sysctl", "-n", "kern.boottime"], 8.0),
    "powerd": (["/usr/bin/pmset", "-g", "log"], 15.0),
    # sfltool 依赖后台任务管理守护进程：实测会整段卡死（连 shell 直接调用都超时），
    # 因此只给短超时并显式标「未测到」，绝不让一次诊断等 15s 或静默显示 0。
    "btm": (["/usr/bin/sfltool", "dumpbtm"], 3.0),
    # launchctl 不依赖那个守护进程，是后台项的稳定兜底来源。
    "launchctl": (["/bin/launchctl", "list"], 5.0),
    "indexing": (["/usr/bin/mdutil", "-sa"], 8.0),
    "filevault": (["/usr/bin/fdesetup", "status"], 8.0),
}


def collect_diagnostic_text(include_btm: bool = False) -> dict[str, str]:
    """采集只读命令：串行 12.8s → 默认跳过 BTM 后约 3s。

    `top` 必须**独占**它的 1 秒采样窗口：若与其他命令并发，诊断自身的 CPU
    会混进 `cpu_instant`，界面又会把数字看错。`top -s 0` 实测并不比 `-s 1` 快，
    所以这约 2.5s 是正确性成本，不再压缩。

    `sfltool`（BTM 后台项）依赖的守护进程实测会整段卡死，单跑就吃掉 3–15s。
    因此**默认不采集**，改由稳定的 `launchctl list` + LaunchAgents plist 兜底；
    只有显式 `include_btm=true` 才去查，且带 3s 硬超时。
    每条命令都有独立硬超时；单条失败只返回空串，由上层标成「未测到」。
    """
    from concurrent.futures import ThreadPoolExecutor

    top_argv, top_timeout = DIAGNOSTIC_COMMANDS["top"]
    result: dict[str, str] = {"top": _diagnostic_run(top_argv, top_timeout)}

    skipped = ("top", "btm") if not include_btm else ("top",)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            key: pool.submit(_diagnostic_run, argv, timeout)
            for key, (argv, timeout) in DIAGNOSTIC_COMMANDS.items()
            if key not in skipped
        }
        for key, future in futures.items():
            result[key] = future.result()
    if not include_btm:
        result["btm"] = ""
    return result


def system_detail_report(include_btm: bool = False) -> dict[str, Any]:
    """只读性能诊断快照（stdio `system.detail` / MCP `system_diagnostics`）。

    全部外部命令都带硬超时；单项失败只让对应字段为空，不影响其余字段。
    `include_btm=True` 才会去查可能卡死后台任务管理守护进程的 BTM 清单。
    """
    import shutil as _shutil
    from datetime import datetime

    text = collect_diagnostic_text(include_btm=include_btm)
    top_text = text["top"]
    processes = parse_top_instant(top_text, limit=20)
    lifetime = parse_ps_lifetime(text["ps"])
    for item in processes:
        extra = lifetime.get(item["pid"], {})
        item["cpu_lifetime"] = extra.get("cpu_lifetime")
        item["rss"] = extra.get("rss", 0)
        if extra.get("name"):
            item["name"] = extra["name"]
    idle = re.findall(r"CPU usage:.*?([\d.]+)%\s*idle", top_text)

    load1 = load5 = load15 = 0.0
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        pass

    memory = {**parse_vm_stat(text["vm_stat"]),
              **parse_swapusage(text["swap"]),
              **parse_memory_pressure(text["pressure"])}
    thermal = parse_thermal(text["therm"])
    power = {**parse_pmset_batt(text["batt"]), **parse_battery_ioreg(text["ioreg"])}

    hardware = parse_hardware(text["hardware"], text["version"], text["build"])
    displays = parse_displays(text["displays"])

    usage = _shutil.disk_usage("/")
    disk = {
        "total": int(usage.total), "used": int(usage.used), "free": int(usage.free),
        "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        **parse_diskutil_info(text["diskutil"]),
        "snapshots": parse_snapshots(text["snapshots"]),
    }

    startup = {**parse_boot_timeline(text["boottime"], text["powerd"]),
               **parse_btm(text["btm"]),
               "launchctl": parse_launchctl_list(text["launchctl"]),
               **_startup_plists()}
    indexing = parse_mdutil_sa(text["indexing"])
    filevault = "On" if "is On" in text["filevault"] else "Off"

    limitations = list(DIAGNOSTIC_LIMITATIONS)
    if not startup.get("available"):
        reason = ("sfltool 超时或后台任务管理守护进程无响应" if include_btm
                  else "默认跳过 sfltool（守护进程实测会整段卡死），可传 include_btm=true 显式采集")
        limitations.insert(0, f"BTM 后台项清单未采集：{reason}；"
                              "enabled_count 的 0 不代表真的没有后台项。请改用 "
                              "startup.launchctl 与 run_at_load / periodic 这三个稳定来源。")

    return {
        "sampled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sample_interval_ms": 1000,
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "cpu_count": os.cpu_count() or 0,
        "cpu_idle_percent": float(idle[-1]) if idle else None,
        "processes": processes,
        "process_metric_note": "cpu_instant = top 二次采样瞬时值；cpu_lifetime = ps %cpu 累计/衰减均值",
        "memory": memory,
        "thermal": thermal,
        "power": power,
        "hardware": hardware,
        "displays": displays,
        "disk": disk,
        "startup": startup,
        "indexing": indexing,
        "filevault": filevault,
        "limitations": limitations,
    }


# ---- 大文件视图 ----

LARGE_FILE_ROOTS = ("Downloads", "Desktop", "Documents", "Movies")
LARGE_FILE_SKIP = frozenset({".git", "node_modules", ".Trash", "Library"})


def large_files(
    home: Path, *, min_bytes: int = 500 * 2**20, limit: int = 200, timeout: float = 15.0
) -> dict[str, Any]:
    """列出用户目录里的大文件（只读，默认 >500 MB）。

    为什么用 `find` 而不是 `os.walk`：`~` 下的 Downloads/Documents 可能有几十万文件，
    Python 遍历要十几秒；`find -size` 是系统实现，实测 0.2s（超时也只拿已完成的部分）。
    """
    home_path = Path(home)
    roots = [home_path / name for name in LARGE_FILE_ROOTS if (home_path / name).is_dir()]
    if not roots:
        return {"items": [], "bytes": 0, "truncated": False, "scanned": 0}

    megabytes = max(1, int(min_bytes / 2**20))
    argv = ["/usr/bin/find", *map(str, roots), "-type", "f", "-size", f"+{megabytes}M"]
    for name in LARGE_FILE_SKIP:
        argv.extend(["-not", "-path", f"*/{name}/*"])
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        found = [line for line in (completed.stdout or "").splitlines() if line.strip()]
        truncated = False
    except subprocess.TimeoutExpired as exc:
        # 超时也要用已经拿到的部分（`TimeoutExpired.stdout` 里是有的）
        raw = exc.stdout or ""
        found = [line for line in raw.decode("utf-8", "replace").splitlines() if line.strip()] if isinstance(raw, bytes) else [line for line in raw.splitlines() if line.strip()]
        truncated = True
    except (OSError, subprocess.SubprocessError):
        return {"items": [], "bytes": 0, "truncated": False, "scanned": 0}

    items: list[dict[str, Any]] = []
    for raw in found[: limit * 4]:
        path = Path(raw)
        try:
            stat_result = path.stat()
        except OSError:
            continue
        if stat_result.st_size < min_bytes:
            continue
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "bytes": int(stat_result.st_size),
                "modified": time.strftime("%Y-%m-%d", time.localtime(stat_result.st_mtime)),
            }
        )
    items.sort(key=lambda item: -int(item["bytes"]))
    kept = items[:limit]
    return {
        "items": kept,
        "bytes": sum(int(item["bytes"]) for item in kept),
        "count": len(items),
        "truncated": truncated or len(items) > limit,
        "scanned": len(found),
        "roots": [str(path).replace(str(home_path), "~") for path in roots],
        "min_bytes": min_bytes,
    }


def trash_paths(
    home: Path,
    paths: Sequence[str],
    *,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """把点名要删的文件/目录移入废纸篓（只接受 home 内的路径）。

    `should_stop`：每项开始前检查一次。取消后**已经移走的不会回滚**（那需要把文件搬回来，
    风险更大），所以返回值里带上 `cancelled` 和 `done`，让界面能如实说"移走了几项、还剩几项"。
    """
    home_path = Path(home).resolve()
    moved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    total_bytes = 0
    for raw in paths:
        if should_stop is not None and should_stop():
            return {
                "status": "cancelled",
                "cancelled": True,
                "moved": moved,
                "failed": failed,
                "bytes": total_bytes,
                "remaining": [str(item) for item in paths[len(moved) + len(failed):]],
            }
        target = Path(str(raw)).expanduser()
        try:
            resolved = target.resolve()
        except OSError:
            failed.append({"path": str(raw), "reason": "unresolvable"})
            continue
        if home_path not in resolved.parents:
            failed.append({"path": str(raw), "reason": "outside home"})
            continue
        if not resolved.exists():
            failed.append({"path": str(raw), "reason": "missing"})
            continue
        try:
            size = int(resolved.stat().st_size) if resolved.is_file() else int(
                _du_sizes([resolved], timeout=5).get(str(resolved), 0)
            )
        except OSError:
            size = 0
        try:
            destination = move_to_trash(resolved, home_path)
        except OSError as exc:
            failed.append({"path": str(raw), "reason": str(exc)[:80]})
            continue
        total_bytes += size
        moved.append({"path": str(resolved), "to": str(destination), "bytes": size})
    return {"moved": moved, "failed": failed, "count": len(moved), "bytes": total_bytes}


# ---- 系统级只读测量（需要一次管理员授权，**只测量不删除**） ----

SYSTEM_SIZE_PATHS = ("/Library/Caches", "/Library/Logs", "/var/log", "/private/var/folders")
SYSTEM_SIZE_TTL = 6 * 3600


def _parse_du(output: str) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for line in (output or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        try:
            kib = int(parts[0])
        except ValueError:
            continue
        sizes[parts[1].strip()] = kib * 1024
    return sizes


def system_sizes(cache_path: Path | None = None, *, ttl: int = SYSTEM_SIZE_TTL) -> dict[str, Any]:
    """读缓存；没有缓存就**无授权**量一遍（数字偏低），并标记 `admin=False`。

    为什么"只测量不删除"：root 域没有"你的废纸篓"，删了不可恢复；而 `du` 只读，
    一次密码换来准确数字，风险最低。
    """
    if cache_path is not None:
        try:
            cached = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = None
        if isinstance(cached, dict) and time.time() - float(cached.get("at") or 0) <= ttl:
            return {**cached, "cached": True}

    code, out, _ = _run_cmd(["/usr/bin/du", "-sk", *SYSTEM_SIZE_PATHS], timeout=15)
    sizes = _parse_du(out)
    return {
        "at": time.time(),
        "admin": False,
        "cached": False,
        "sizes": sizes,
        "paths": list(SYSTEM_SIZE_PATHS),
        "note": "未授权：系统目录读不全，数字可能明显偏低。",
        "exit": code,
    }


def system_sizes_cached(cache_path: Path | None, *, ttl: int = SYSTEM_SIZE_TTL) -> dict[str, Any]:
    """**只读缓存**的系统目录体积：不发 `du`，不弹授权。

    为什么不在页面加载时跑 `du`（2026-10-20 真机自测）：首次进磁盘页同步跑
    `du -sk /private/var/folders`，磁盘一忙就会阻塞 20 多秒（实测 8s+15s 两个超时叠加），
    页面像卡死。测量只该发生在用户**点击授权按钮**那一刻。
    """
    if cache_path is None:
        return {}
    try:
        cached = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(cached, dict):
        return {}
    if time.time() - float(cached.get("at") or 0) > ttl:
        return {}
    return {**cached, "cached": True}


# 只允许动这三个根**下面**的条目；根本身不行（否则等于搬走整个 /Library/Caches）。
SYSTEM_TRASH_ROOTS: tuple[Path, ...] = (
    Path("/Library/Caches"),
    Path("/Library/Logs"),
    Path("/var/log"),
)


def _applescript_literal(text: str) -> str:
    """AppleScript 字符串字面量（只处理反斜杠与双引号）。"""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def system_trash_paths(
    paths: list[str],
    *,
    runner: Any | None = None,
    trash_dir: Path | None = None,
) -> dict[str, Any]:
    """把系统级目录**整目录**移进"当前用户"的废纸篓（需一次管理员授权）。

    为什么不是删除：废纸篓里的东西还能拿回来；这也是我们敢碰 root 域的前提。
    做不到的部分（别处已写明）：文件属主是 root，**清空废纸篓可能还要授权**，
    且 Finder 的「放回原处」对它们不可用。

    参数：
    - `paths`：要搬的绝对路径（只接受 `SYSTEM_TRASH_ROOTS` 的**子项**）；
    - `runner`：测试注入，签名同 `subprocess.run`；
    - `trash_dir`：测试注入，默认 `~/.Trash`。
    """
    target_trash = Path(trash_dir) if trash_dir is not None else Path.home() / ".Trash"
    run = runner or subprocess.run

    accepted: list[Path] = []
    failed: list[dict[str, str]] = []
    for raw in paths:
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text)
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            failed.append({"path": text, "reason": "路径无法解析"})
            continue
        # 根也要 resolve：macOS 上 /var 是 /private/var 的软链，
        # 否则 `/var/log/xxx` 解析后永远匹配不上 `/var/log`（真机上等于这个根失效）。
        roots = tuple(root.resolve(strict=False) for root in SYSTEM_TRASH_ROOTS)
        inside = any(root in resolved.parents for root in roots)
        if not inside:
            failed.append({"path": text, "reason": "不在允许范围（只动 /Library/Caches、/Library/Logs、/var/log 的子项）"})
            continue
        if not candidate.exists():
            failed.append({"path": text, "reason": "不存在"})
            continue
        accepted.append(resolved)

    if not accepted:
        return {"status": "refused", "moved": [], "failed": failed, "trash": str(target_trash)}

    stamp = time.strftime("%Y%m%d-%H%M%S")
    script_lines = ["set -e"]
    for index, source in enumerate(accepted):
        dest = target_trash / f"{source.name}-{stamp}-{index}"
        script_lines.append(f"/bin/mv {shlex.quote(str(source))} {shlex.quote(str(dest))}")

    with tempfile.TemporaryDirectory(prefix="mc-system-trash-") as tmp:
        script_path = Path(tmp) / "move.sh"
        script_path.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
        script_path.chmod(0o700)
        command = [
            "/usr/bin/osascript",
            "-e",
            f"do shell script {_applescript_literal('/bin/sh ' + str(script_path))}"
            " with administrator privileges",
        ]
        try:
            result = run(command, capture_output=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "status": "error",
                "moved": [],
                "failed": [{"path": str(item), "reason": str(exc)} for item in accepted],
                "trash": str(target_trash),
            }

    stderr = getattr(result, "stderr", b"") or b""
    text_err = stderr.decode("utf-8", "replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr)
    if getattr(result, "returncode", 1) != 0:
        cancelled = "User canceled" in text_err or "-128" in text_err
        return {
            "status": "cancelled" if cancelled else "error",
            "moved": [],
            "failed": [{"path": str(item), "reason": text_err.strip()[:200] or "授权未通过"} for item in accepted],
            "trash": str(target_trash),
        }
    return {
        "status": "ok",
        "moved": [str(item) for item in accepted],
        "failed": failed,
        "trash": str(target_trash),
    }


def system_sizes_admin(cache_path: Path | None = None) -> dict[str, Any]:
    """弹**一次**管理员授权，读准系统目录体积（只读，不删任何文件）。

    用 `osascript ... with administrator privileges` 而不是让 Python 自己 sudo：
    这样系统弹的是标准授权框，进程本身不提权；脚本里只有固定路径，没有用户输入。
    """
    quoted = " ".join(SYSTEM_SIZE_PATHS)
    script = f'do shell script "/usr/bin/du -sk {quoted} 2>/dev/null" with administrator privileges'
    try:
        completed = subprocess.run(
            ["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=180
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"at": time.time(), "admin": False, "cached": False, "sizes": {},
                "paths": list(SYSTEM_SIZE_PATHS), "note": f"授权失败：{exc}", "exit": 1}
    if completed.returncode != 0:
        return {"at": time.time(), "admin": False, "cached": False, "sizes": {},
                "paths": list(SYSTEM_SIZE_PATHS),
                "note": (completed.stderr or "").strip()[:160] or "已取消授权", "exit": completed.returncode}
    result = {
        "at": time.time(),
        "admin": True,
        "cached": False,
        "sizes": _parse_du(completed.stdout),
        "paths": list(SYSTEM_SIZE_PATHS),
        "note": "已授权读取（只测量，不删除任何文件）。",
        "exit": 0,
    }
    if cache_path is not None:
        try:
            Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
            Path(cache_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return result

CASK_INFO_TIMEOUT = 20.0



BREW_CANDIDATES = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")


def _brew_path() -> str:
    for candidate in BREW_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    found = shutil.which("brew")
    return found or ""


def _run_cmd(argv: list[str], *, timeout: float) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return (
        int(getattr(completed, "returncode", 1) or 0),
        str(getattr(completed, "stdout", "") or ""),
        str(getattr(completed, "stderr", "") or ""),
    )



def app_version(app_path: str) -> str:
    """读某个 .app 的版本号（`CFBundleShortVersionString`，退回 `CFBundleVersion`）。

    Sparkle 更新是**应用自己**完成的，我们只能对比前后版本号来判断是否真的更新了——
    这比"点了按钮就当更新了"诚实。
    """
    try:
        with (Path(app_path) / "Contents" / "Info.plist").open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return ""
    return str(data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or "")


# 常见浏览器的 bundle 路径：只用来给"浏览器缓存"那几行配图标。
BROWSER_BUNDLES: tuple[tuple[str, str], ...] = (
    ("Safari", "/Applications/Safari.app"),
    ("Google Chrome", "/Applications/Google Chrome.app"),
    ("Firefox", "/Applications/Firefox.app"),
    ("Microsoft Edge", "/Applications/Microsoft Edge.app"),
    ("Brave Browser", "/Applications/Brave Browser.app"),
    ("Arc", "/Applications/Arc.app"),
)

ICON_CACHE_TTL = 7 * 24 * 3600


_SPARKLE_NS = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"


def _version_key(text: str) -> tuple[int, ...]:
    """版本号比较键：`1.2.3 (456)` → (1, 2, 3, 456)。非数字段直接忽略。"""
    numbers = re.findall(r"\d+", str(text or ""))
    return tuple(int(value) for value in numbers[:4]) or (0,)


def _sparkle_is_newer(*, latest_build: str, latest_short: str,
                      installed_build: str, installed_short: str) -> bool:
    """谁更新：优先比构建号（两边都有才算），否则比营销版本。

    这是 Sparkle 自己的判定顺序；只比营销版本会在"版本号没变、构建号递增"时漏报。
    """
    if latest_build and installed_build:
        left, right = _version_key(latest_build), _version_key(installed_build)
        if left != right:
            return left > right
    if not installed_short:
        return True
    return _version_key(latest_short) > _version_key(installed_short)


def sparkle_latest_item(appcast_xml: str) -> dict[str, str]:
    """从 appcast 里取**构建号最高**的那一项，同时给出它的营销版本。

    为什么不能只比营销版本（2026-10-23 对照 Updraft 补）：appcast 里允许
    `shortVersionString` 相同而 `sparkle:version`（构建号）递增，只比前者会把
    "新版" 判成 "已是最新"。
    """
    if not appcast_xml.strip():
        return {}
    try:
        tree = ET.fromstring(appcast_xml)
    except ET.ParseError:
        return {}

    items: list[dict[str, str]] = []
    for element in tree.iter():
        build = ""
        short = ""
        for key, value in element.attrib.items():
            text = str(value or "").strip()
            if not text:
                continue
            if key.endswith("}version"):
                build = text
            elif key.endswith("}shortVersionString"):
                short = text
        if build or short:
            items.append({"build": build, "short": short})
    if not items:
        return {}

    with_build = [item for item in items if item["build"]]
    if with_build:
        best = max(with_build, key=lambda item: _version_key(item["build"]))
    else:
        best = max(items, key=lambda item: _version_key(item["short"]))
    return {"build": best["build"], "short": best["short"] or best["build"]}


def sparkle_latest_version(appcast_xml: str) -> str:
    """从 Sparkle 的 appcast（RSS）里取**最高**版本号。

    注意：`sparkle:version` / `sparkle:shortVersionString` 是 `<enclosure>` 的**属性**，
    不是子元素（第一版按子元素找，结果永远是空——本机 4 个应用全被判成"无法确认"）。
    优先用 shortVersionString（营销版本，如 1.2.3），没有再退回 version（构建号）。
    """
    if not appcast_xml.strip():
        return ""
    try:
        tree = ET.fromstring(appcast_xml)
    except ET.ParseError:
        return ""

    marketing: list[str] = []
    builds: list[str] = []
    for element in tree.iter():
        for key, value in element.attrib.items():
            text = str(value or "").strip()
            if not text:
                continue
            if key.endswith("}shortVersionString"):
                marketing.append(text)
            elif key.endswith("}version"):
                builds.append(text)
    for candidates in (marketing, builds):
        if candidates:
            return max(candidates, key=_version_key)
    return ""


def appstore_apps(home: Path, *, system: bool = True) -> list[dict[str, Any]]:
    """列出从 App Store 安装的应用（包内 `Contents/_MASReceipt` 是商店安装的凭据）。"""
    found: list[dict[str, Any]] = []
    for base in _app_dirs(home, system=system):
        if not base.is_dir():
            continue
        for app in sorted(base.glob("*.app")):
            if not (app / "Contents" / "_MASReceipt").exists():
                continue
            identity = read_app_identity(app)
            found.append(
                {
                    "name": identity.get("name") or app.stem,
                    "bundle_id": identity.get("bundle_id", ""),
                    "version": _app_short_version(app),
                    "path": str(app),
                }
            )
    return found


def appstore_check(
    apps: list[dict[str, Any]] | None = None,
    *,
    fetcher: Callable[[str], str] | None = None,
    timeout: float = 6.0,
) -> list[dict[str, Any]]:
    """用 `itunes.apple.com/lookup` 查商店最新版本。

    为什么不用 `mas`（2026-10-23）：`mas` 要求已登录 App Store、且经常被系统代理拦住；
    lookup 接口**免登录、无鉴权**。两条路互补：mas 能给"已购未装"的清单，lookup 只对已装的。

    两个实测坑（Updraft 的记录，已按此实现）：
    - 查不到时返回的是 **HTTP 200 + 空数组**，不是 404；
    - `bundleId` 要**原样拼**（`5ZSL2CJU2T.com.dingtalk.mac` 直接命中，剥掉前缀反而 0 条）。
    """
    from concurrent.futures import ThreadPoolExecutor
    import json as _json
    import urllib.parse
    import urllib.request

    if apps is None:
        apps = appstore_apps(Path.home())

    def fetch(url: str) -> str:
        if fetcher is not None:
            return fetcher(url)
        request = urllib.request.Request(url, headers={"User-Agent": "MacCleaner"})
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.read(300_000).decode("utf-8", "replace")

    def inspect(app: dict[str, Any]) -> dict[str, Any]:
        bundle_id = str(app.get("bundle_id") or "").strip()
        if not bundle_id:
            return {**app, "latest": "", "status": "unknown", "update_available": False,
                    "reason": "没有 bundle id"}
        url = ("https://itunes.apple.com/lookup?bundleId="
               + urllib.parse.quote(bundle_id) + "&country=cn")
        try:
            payload = _json.loads(fetch(url))
        except Exception as exc:  # noqa: BLE001
            return {**app, "latest": "", "status": "unknown", "update_available": False,
                    "reason": f"查询失败（{type(exc).__name__}）"}
        results = payload.get("results") or []
        if not results:
            # 200 + 空数组：应用没在商店上架（或区域不符），如实说，不假装最新。
            return {**app, "latest": "", "status": "unknown", "update_available": False,
                    "reason": "商店上查不到"}
        latest = str(results[0].get("version") or "")
        installed = str(app.get("version") or "")
        if not latest:
            return {**app, "latest": "", "status": "unknown", "update_available": False,
                    "reason": "商店条目没有版本号"}
        newer = _version_key(latest) > _version_key(installed) if installed else True
        return {**app, "latest": latest, "status": "ok", "update_available": bool(newer),
                "reason": "" if newer else "已是最新"}

    if not apps:
        return []
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(inspect, apps))


def undetectable_apps(home: Path, report: dict[str, Any]) -> list[dict[str, Any]]:
    """装了、但没有任何公开更新源的应用。

    判定：已安装列表 − Sparkle − Electron − brew cask − App Store 已购。
    剩下的（Steam / Adobe / JetBrains / Epic…）**由应用自身更新**，第三方查不到版本，
    所以只标注、不猜——静默丢弃才是真的"扫描有问题"。
    """
    covered: set[str] = set()
    for item in report.get("sparkle") or []:
        covered.add(str(item.get("path") or ""))
    for item in report.get("electron") or []:
        covered.add(str(item.get("path") or ""))

    cask_names: set[str] = set()
    try:
        import subprocess

        out = subprocess.run(["brew", "list", "--cask"], capture_output=True, text=True, timeout=8)
        cask_names = {line.strip() for line in out.stdout.splitlines() if line.strip()}
    except Exception:  # noqa: BLE001
        cask_names = set()

    found: list[dict[str, Any]] = []
    for app in list_applications(home=home, limit=500):
        path = str(app.get("path") or "")
        if path in covered:
            continue
        # App Store 应用有自己的通道（mas / 商店更新），不该落进"无法检测"。
        # 2026-10-23 实测：Logic Pro 同时出现在"App Store 更新"和这一档，自相矛盾。
        if (Path(path) / "Contents" / "_MASReceipt").exists():
            continue
        name = str(app.get("name") or "")
        slug = Path(path).stem.lower().replace(" ", "-")
        if slug in cask_names or name.lower().replace(" ", "-") in cask_names:
            continue
        found.append({"name": name, "path": path, "reason": "由应用自身更新（无公开更新源）"})
    return found


def _read_app_update_yml(app: Path) -> dict[str, str]:
    """读 Electron 打包的 `Contents/Resources/app-update.yml`（electron-builder 产物）。

    里面写着这个 App 自己的更新源：`provider: generic` + `url`，或 `provider: github` + `owner`/`repo`。
    读它不是"猜版本"——是 App 自己声明去哪查。
    """
    path = app / "Contents" / "Resources" / "app-update.yml"
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    import re

    cfg: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^\s*([A-Za-z_]+):\s*(.+?)\s*$", line)
        if match:
            cfg[match.group(1)] = match.group(2).strip("'\"")
    return cfg


def _app_short_version(app: Path) -> str:
    """读 `CFBundleShortVersionString`（营销版本号，和 appcast/latest-mac.yml 同一口径）。

    注意：`read_app_identity` 只给 bundle id 与名字，不含版本——这里必须自己读，
    否则"已装版本"为空会被判成"有更新"（2026-10-23 实测踩到：4 个 App 全被误报）。
    """
    import plistlib

    try:
        with (app / "Contents" / "Info.plist").open("rb") as handle:
            data = plistlib.load(handle)
    except Exception:  # noqa: BLE001 - 坏 plist 不该让整页失败
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or "").strip()


def electron_apps(home: Path, *, system: bool = True) -> list[dict[str, Any]]:
    """列出**自带 Electron 更新源**的应用。

    为什么值得单独一层（2026-10-23）：本机 9 个 App 有 `app-update.yml`（Notion、抖音、Kimi Code…），
    Sparkle 完全看不到它们——只认 `SUFeedURL` 会漏掉半个应用市场。
    """
    found: list[dict[str, Any]] = []
    for base in _app_dirs(home, system=system):
        if not base.is_dir():
            continue
        for app in sorted(base.glob("*.app")):
            cfg = _read_app_update_yml(app)
            if not cfg or not cfg.get("provider"):
                continue
            found.append(
                {
                    "name": app.stem,
                    "path": str(app),
                    "version": _app_short_version(app),
                    "provider": cfg.get("provider", ""),
                    "url": cfg.get("url", ""),
                    "owner": cfg.get("owner", ""),
                    "repo": cfg.get("repo", ""),
                    "channel": cfg.get("channel", ""),
                }
            )
    return found


def electron_check(
    apps: list[dict[str, Any]] | None = None,
    *,
    fetcher: Callable[[str], str] | None = None,
    timeout: float = 6.0,
) -> list[dict[str, Any]]:
    """按每个 App 声明的更新源查最新版本。

    支持：`generic`（拉 `{url}/latest-mac.yml`）与 `github`（Releases API）。
    `custom` 或 url 为空的，**如实标"无法检查"**，不猜版本。
    """
    from concurrent.futures import ThreadPoolExecutor
    import json as _json
    import urllib.request

    if apps is None:
        apps = electron_apps(Path.home())

    def fetch(url: str) -> str:
        if fetcher is not None:
            return fetcher(url)
        request = urllib.request.Request(url, headers={"User-Agent": "MacCleaner"})
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 只允许 http(s)
            return response.read(500_000).decode("utf-8", "replace")

    def inspect(app: dict[str, Any]) -> dict[str, Any]:
        provider = str(app.get("provider") or "")
        latest = ""
        reason = ""
        if provider == "generic":
            base = str(app.get("url") or "").strip()
            if not base:
                reason = "更新源里没有地址"
            else:
                for name in ("latest-mac.yml", "latest.yml"):
                    try:
                        text = fetch(f"{base.rstrip('/')}/{name}")
                    except Exception as exc:  # noqa: BLE001 - 网络问题不该拖垮整页
                        # 连接超时 = 整台主机不可达；换文件名还是同一主机，再等一个超时
                        # 只是白等（实测 BaiduNetdisk/Canva/Kimi Code 各 6s+6s=12s）。
                        # 非超时错误（404/解析失败等）仍照常回退试第二个名字。
                        if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                            break
                        continue
                    import re as _re

                    match = _re.search(r"^version:\s*(\S+)", text, _re.M)
                    if match:
                        latest = match.group(1).strip("'\"")
                        break
                if not latest and not reason:
                    reason = "更新源不可用（拿不到 latest-mac.yml）"
        elif provider == "github":
            owner, repo = app.get("owner", ""), app.get("repo", "")
            if not owner or not repo:
                reason = "更新源里没有仓库信息"
            else:
                try:
                    raw = fetch(f"https://api.github.com/repos/{owner}/{repo}/releases/latest")
                    latest = str(_json.loads(raw).get("tag_name") or "").lstrip("v")
                except Exception as exc:  # noqa: BLE001
                    reason = f"GitHub 查询失败（{type(exc).__name__}）"
                if not latest and not reason:
                    reason = "GitHub 上没有正式版本"
        else:
            reason = f"更新源类型不支持（{provider or '未知'}）"

        installed = str(app.get("version") or "")
        if not latest:
            return {**app, "latest": "", "status": "unknown", "update_available": False,
                    "reason": reason or "无法检查"}
        if not installed:
            # 读不到已装版本 → 只能说"查到了最新版本，但没法比对"，不能报"有更新"。
            return {**app, "latest": latest, "status": "unknown", "update_available": False,
                    "reason": "读不到已装版本"}
        newer = _version_key(latest) > _version_key(installed)
        return {
            **app,
            "latest": latest,
            "status": "ok",
            "update_available": bool(newer),
            "reason": "" if newer else "已是最新",
        }

    if not apps:
        return []
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(inspect, apps))


def sparkle_check(
    apps: list[dict[str, Any]] | None = None,
    *,
    fetcher: Callable[[str], str] | None = None,
    timeout: float = 6.0,
) -> list[dict[str, Any]]:
    """给每个 Sparkle 应用查一次 appcast，判断**是否真的有更新**。

    为什么必须查（2026-10-21 用户反馈）：只按"装了 Sparkle 框架"就列出来并给
    「在应用内更新」按钮，等于替用户断言"它有更新"——本机 4 个里可能 3 个是最新的。
    """
    from concurrent.futures import ThreadPoolExecutor
    import urllib.request

    if apps is None:
        apps = sparkle_apps(Path.home())

    def fetch(url: str) -> str:
        if fetcher is not None:
            return fetcher(url)
        request = urllib.request.Request(url, headers={"User-Agent": "MacCleaner"})
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 只允许 http(s)
            return response.read(2_000_000).decode("utf-8", "replace")

    def inspect(app: dict[str, Any]) -> dict[str, Any]:
        feed = str(app.get("feed") or "").strip()
        parsed = urlparse(feed) if feed else None
        if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return {**app, "status": "unknown", "reason": "没有可用的更新源", "update_available": False}
        try:
            best = sparkle_latest_item(fetch(feed))
        except Exception as exc:  # noqa: BLE001 - 网络问题不该拖垮整页
            return {**app, "status": "unknown", "reason": f"更新源不可达（{type(exc).__name__}）", "update_available": False}
        latest = best.get("short") or best.get("build") or ""
        if not latest:
            return {**app, "status": "unknown", "reason": "更新源里没有版本信息", "update_available": False}
        installed = str(app.get("version") or "")
        installed_build = str(app.get("build") or "")
        newer = _sparkle_is_newer(
            latest_build=best.get("build", ""),
            latest_short=best.get("short", "") or latest,
            installed_build=installed_build,
            installed_short=installed,
        )
        return {
            **app,
            "latest": latest,
            "latest_build": best.get("build", ""),
            "status": "ok",
            "update_available": bool(newer),
            "reason": "" if newer else "已是最新",
        }

    if not apps:
        return []
    with ThreadPoolExecutor(max_workers=min(4, len(apps))) as pool:
        return list(pool.map(inspect, apps))


def app_icon_data_uri(app_path: str, *, size: int = 32) -> str:
    """把某个 `.app` 的图标转成 data URI（32px PNG，约 2 KB）。

    为什么要转：`NSWorkspace` 需要原生桥；`sips` 是系统自带工具，实测 3 个图标共 0.10s。
    图标来自**用户自己机器上已安装的应用**，不随包分发任何厂商素材。
    """
    bundle = Path(app_path)
    if not bundle.is_dir():
        return ""
    resources = bundle / "Contents" / "Resources"
    icon: Path | None = None
    try:
        with (bundle / "Contents" / "Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
        name = str(info.get("CFBundleIconFile") or "")
        if name:
            candidate = resources / (name if name.endswith(".icns") else name + ".icns")
            if candidate.is_file():
                icon = candidate
    except Exception:  # noqa: BLE001 - 有的应用 Info.plist 本身是坏的（实测 ExpatError）
        icon = None
    if icon is None:
        try:
            icon = next(iter(sorted(resources.glob("*.icns"))), None)
        except OSError:
            icon = None
    if icon is None:
        return ""
    # sips 不接受 `/dev/stdout` 作为输出（实测返回空），必须落到临时文件再读回来。
    with tempfile.TemporaryDirectory(prefix="mc-icon-") as tmp:
        out = Path(tmp) / "icon.png"
        try:
            result = subprocess.run(
                ["/usr/bin/sips", "-s", "format", "png",
                 "--resampleHeightWidth", str(size), str(size), str(icon), "--out", str(out)],
                capture_output=True, timeout=8,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if result.returncode != 0 or not out.is_file():
            return ""
        try:
            payload = out.read_bytes()
        except OSError:
            return ""
    if not payload:
        return ""
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")



def icons_for(
    paths: Sequence[str], cache_path: Path | None = None, *, ttl: int = ICON_CACHE_TTL
) -> dict[str, str]:
    """批量取应用图标：`{app 路径: data URI}`，按路径 + mtime 缓存。

    39 个应用 × ~30ms ≈ 1.2s，所以**必须**缓存（否则每次进卸载页都要等）。
    只处理真实存在的 `.app`，取不到就跳过（页面退回内置 SVG 图标）。
    """
    entries: dict[str, Any] = {}
    if cache_path is not None:
        try:
            cached = json.loads(Path(cache_path).read_text(encoding="utf-8"))
            entries = cached.get("apps") or {}
        except (OSError, json.JSONDecodeError):
            entries = {}
    now = time.time()
    icons: dict[str, str] = {}
    dirty = False
    for raw in paths:
        bundle = Path(str(raw))
        if not bundle.is_dir():
            continue
        try:
            mtime = bundle.stat().st_mtime
        except OSError:
            continue
        entry = entries.get(str(bundle))
        if isinstance(entry, dict) and entry.get("mtime") == mtime and entry.get("uri"):
            if now - float(entry.get("at") or 0) <= ttl:
                icons[str(bundle)] = str(entry["uri"])
                continue
        uri = app_icon_data_uri(str(bundle))
        if not uri:
            continue
        icons[str(bundle)] = uri
        entries[str(bundle)] = {"mtime": mtime, "uri": uri, "at": now}
        dirty = True
    if cache_path is not None and dirty:
        try:
            Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(cache_path).with_suffix(".tmp")
            tmp.write_text(json.dumps({"apps": entries}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return icons

def browser_icons(cache_path: Path | None = None, *, ttl: int = ICON_CACHE_TTL) -> dict[str, str]:
    """已安装浏览器的 `{名称: data URI}`；按应用 mtime 缓存，装/升级后自动刷新。"""
    cached: dict[str, Any] = {}
    if cache_path is not None:
        try:
            cached = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = {}
    entries: dict[str, Any] = cached.get("apps") or {}
    now = time.time()
    icons: dict[str, str] = {}
    dirty = False
    for name, bundle in BROWSER_BUNDLES:
        path = Path(bundle)
        if not path.is_dir():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        entry = entries.get(bundle)
        if isinstance(entry, dict) and entry.get("mtime") == mtime and entry.get("uri"):
            age = now - float(entry.get("at") or 0)
            if age <= ttl:
                icons[name] = str(entry["uri"])
                continue
        uri = app_icon_data_uri(bundle)
        if uri:
            icons[name] = uri
            entries[bundle] = {"mtime": mtime, "uri": uri, "at": now}
            dirty = True
    if cache_path is not None and dirty:
        try:
            Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(cache_path).with_suffix(".tmp")
            tmp.write_text(json.dumps({"apps": entries}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return icons

def parse_cask_targets(payload: str) -> dict[str, str]:
    """`brew info --cask --json=v2` → `{app 路径: cask token}`。

    cask token 与 app 名并不同名（`ollama-app` → `Ollama.app`、`devin-desktop` → `Devin.app`），
    靠名字猜必错，所以只认 artifacts 里的 target 路径。
    """
    try:
        data = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return {}
    mapping: dict[str, str] = {}
    for cask in data.get("casks") or []:
        if not isinstance(cask, dict):
            continue
        token = str(cask.get("token") or "")
        if not token:
            continue
        for artifact in cask.get("artifacts") or []:
            if isinstance(artifact, dict) and artifact.get("target"):
                mapping[str(artifact["target"])] = token
    return mapping


def cask_app_map(*, runner: Any | None = None) -> dict[str, str]:
    """当前已安装 cask 的 `{app 路径: token}`；brew 不可用/失败就返回空。"""
    binary = _brew_path()
    if not binary:
        return {}
    code, out, _ = _run_cmd([binary, "list", "--cask"], timeout=15)
    if code != 0:
        return {}
    tokens = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if not tokens:
        return {}
    code, info, _ = _run_cmd(
        [binary, "info", "--cask", "--json=v2", *tokens], timeout=CASK_INFO_TIMEOUT
    )
    if code != 0:
        return {}
    return parse_cask_targets(info)


def uninstall_cask(token: str, *, runner: Any | None = None) -> dict[str, Any]:
    """用 Homebrew 卸载 cask（只在界面显式点击时调用）。

    cask 装的 app 如果只把 .app 拖进废纸篓，`brew list --cask` 仍认为它装着，
    下次 `brew upgrade` 会"复活"或报错。
    """
    binary = _brew_path()
    if not binary:
        return {"status": "missing-tool", "token": token, "output": "brew 不可用"}
    code, out, err = _run_cmd([binary, "uninstall", "--cask", token], timeout=300)
    return {
        "status": "ok" if code == 0 else "failed",
        "token": token,
        "exit": code,
        "output": (out or err or "").strip()[-800:],
    }


def _update_key(item: dict[str, Any]) -> str:
    """稳定 id：`manager|kind|name`。

    为什么不用索引：索引只在"刚刚那次 discover_updates()"里成立，界面把项目分组/排序后
    再回传就错位；而且检查与执行之间包列表一变，索引指向的就不是同一个包了（原生界面会踩到）。
    """
    return f"{item.get('manager') or ''}|{item.get('kind') or ''}|{item.get('name') or ''}"

def select_updates(
    items: list[dict[str, Any]], ids: list[str]
) -> list[dict[str, Any]]:
    """按 id 选包：**同时接受索引与稳定键**（老界面传索引，新界面传键）。"""
    wanted = {str(value) for value in ids}
    return [
        item
        for index, item in enumerate(items)
        if str(index) in wanted or _update_key(item) in wanted
    ]



@dataclass
class SessionDeps:
    """会话要用的内核能力。默认真实实现，测试可整体替换（全部是零参/简单参的函数）。"""

    audit: Callable[[], dict[str, Any]]
    plan: Callable[[], dict[str, Any]]
    clean: Callable[[], dict[str, Any]]
    # 带批准 id 的执行入口：界面点过的那批 target id。没有它只能走无参 `clean`（dry-run）。
    clean_approved: Callable[[list[str], list[str]], dict[str, Any]] | None = None
    # 打开废纸篓（完成页的按钮）。默认不做事，真实实现由 deps 注入。
    open_trash: Callable[[], None] | None = None
    # 在 Finder 中显示（右键菜单）。会话负责白名单校验。
    reveal: Callable[[str], None] | None = None
    # 打开 App Store 更新页（mas 不可用时的合法兜底）。
    open_app_store: Callable[[], None] | None = None
    # 打开某个应用，让它的 Sparkle 更新器自己工作。
    open_app: Callable[[str], None] | None = None
    # 自带 Sparkle 更新器的应用列表（随更新结果一起渲染）。
    sparkle_apps: Callable[[], list[dict[str, Any]]] = lambda: []
    # 孤儿残留体检：扫描与清理（清理只允许页面出现过的路径）。
    orphans_scan: Callable[[], dict[str, Any]] | None = None
    orphans_apply: Callable[[list[str]], dict[str, Any]] | None = None
    # 用 Homebrew 卸载 cask（只在预览页显式点击时调用）。
    uninstall_cask: Callable[[str], dict[str, Any]] | None = None
    # 读某个 .app 的版本号（判断 Sparkle 是否真的更新了）。
    app_version: Callable[[str], str] | None = None
    # 已安装浏览器的图标（data URI），给"浏览器缓存"那一行配真实图标。
    browser_icons: Callable[[], dict[str, str]] | None = None
    # 批量取应用图标（卸载列表 / Sparkle 行）。
    app_icons: Callable[[list[str]], dict[str, str]] | None = None
    # 大文件视图：扫描 + 移入废纸篓。
    large_files: Callable[[], dict[str, Any]] | None = None
    trash_paths: Callable[[list[str]], dict[str, Any]] | None = None
    # 系统级目录体积：只测量（第二次可走一次性授权）。
    system_sizes: Callable[[], dict[str, Any]] | None = None
    # 只读缓存（页面加载用）：不发 du、不弹授权。
    system_sizes_cached: Callable[[], dict[str, Any]] | None = None
    # 把系统级目录移进用户废纸篓（需一次管理员授权）。
    system_trash_paths: Callable[[list[str]], dict[str, Any]] | None = None
    system_sizes_admin: Callable[[], dict[str, Any]] | None = None
    # 只读的"看一眼"页面（磁盘/系统）。
    disk: Callable[[], dict[str, Any]] = lambda: {}
    # 磁盘钻取：传目录路径，返回下一级条目。
    system: Callable[[], dict[str, Any]] = lambda: {}
    # 只读性能诊断（瞬时 CPU / 内存压力 / 开机项 / 磁盘健康）；默认空，测试可整体替换。
    system_detail: Callable[[], dict[str, Any]] = lambda: {}
    # 清理历史（读回执文件）。
    history: Callable[[], dict[str, Any]] = lambda: {}
    apps: Callable[[], list[dict[str, Any]]] = lambda: []
    skills: Callable[[], list[dict[str, Any]]] = lambda: []
    uninstall_plan: Callable[..., dict[str, Any]] = lambda **_kwargs: {}
    uninstall_apply: Callable[..., dict[str, Any]] = lambda **_kwargs: {"status": "refused"}
    updates_check: Callable[..., dict[str, Any]] = lambda: {"items": [], "count": 0, "notes": []}
    updates_apply: Callable[..., dict[str, Any]] = lambda **_kwargs: {"status": "refused", "groups": []}
    # 强制重查（绕过 120s 缓存）；不传就退回 updates_check。
    updates_refresh: Callable[[], dict[str, Any]] | None = None


# 「更新」页检查的缓存（2026-12-17）：一次实测 27–31s，来回切页签不该重跑。
UPDATES_CHECK_TTL_SECONDS = 120


def _updates_check_cache_file(state_path: Path) -> Path:
    return Path(state_path) / "updates-check-cache.json"


def _read_updates_check_cache(state_path: Path) -> dict[str, Any] | None:
    try:
        entry = json.loads(_updates_check_cache_file(state_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(entry, dict):
        return None
    checked_at = float(entry.get("checked_at") or 0)
    age = time.time() - checked_at
    if not (0 <= age <= UPDATES_CHECK_TTL_SECONDS):
        return None
    found = entry.get("found")
    if not isinstance(found, dict):
        return None
    return {**found, "checked_at": checked_at, "cached": True}


def _write_updates_check_cache(state_path: Path, found: dict[str, Any]) -> None:
    path = _updates_check_cache_file(state_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"checked_at": found.get("checked_at"), "found": found}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        pass


def _invalidate_updates_check_cache(state_path: Path) -> None:
    try:
        _updates_check_cache_file(state_path).unlink()
    except OSError:
        pass


def build_deps(
    *,
    home: Path | None = None,
    root: Path | None = None,
    state_root: Path | None = None,
    dry_run: bool = False,
) -> SessionDeps:
    """真实装配。`dry_run=True` 时 clean 不落盘（给自测用）。"""
    home_path = Path(home) if home is not None else Path.home()
    root_path = Path(root) if root is not None else home_path
    state_path = Path(state_root) if state_root is not None else home_path / ".maccleaner" / "state"

    def manager() -> StorageManager:
        return StorageManager(_context(home_path, root_path))

    def approved_manager(approved: Sequence[str], confirm: Sequence[str] = ()) -> StorageManager:
        """真正执行用的上下文：**apply=True 且带上批准的目标 id**。

        2026-10-19 真机抓到的问题：原来 clean() 用的是默认上下文（`dry_run=True, apply=False`），
        内核只回了一份"计划"，页面却发布了"完成"——用户看到"清理完成"，文件一个都没动。
        另外 `enforce_approved_scope=True` 让内核只动批准过的目标，与"先给清单再清"的承诺一致。
        """
        return StorageManager(
            _context(
                home_path,
                root_path,
                apply=True,
                dry_run=False,
                approved_targets=frozenset(str(item) for item in approved if str(item)),
                # 高风险项（~/Downloads、Docker 数据…）内核要求**单独确认**，不传就只能被 blocked。
                confirm_targets=frozenset(str(item) for item in confirm if str(item)),
                require_explicit_plan=True,
                enforce_approved_scope=True,
                # 界面承诺"一律移入废纸篓（可恢复）"：缓存/日志也要走废纸篓，不能直接抹掉。
                prefer_trash=True,
            )
        )

    def report_of(mode: str) -> dict[str, Any]:
        instance = manager()
        if mode == "audit":
            return instance.audit().to_dict()
        if mode == "plan":
            return instance.plan().to_dict()
        return instance.clean().to_dict()

    def audit() -> dict[str, Any]:
        return scan_report(home=home_path, root=root_path, state_root=state_path)

    def rescan() -> dict[str, Any]:
        return scan_report(home=home_path, root=root_path, state_root=state_path, force=True)

    def plan() -> dict[str, Any]:
        return report_of("plan")

    def clean(
        approved: Sequence[str] = (),
        confirm: Sequence[str] = (),
        *,
        should_stop: Callable[[], bool] | None = None,
        skip_protected: bool = False,
    ) -> dict[str, Any]:
        """执行清理。

        `approved` 必须由调用方给出（界面上就是用户点过的那批 target id）；
        没给就**拒绝执行**，而不是"尽力清一点"——空批准不等于全部批准。
        """
        wanted = [str(item) for item in approved if str(item)]
        if dry_run:
            return report_of("plan")
        if not wanted:
            return {
                "mode": "clean",
                "plan_items": [],
                "actual_reclaimed_bytes": 0,
                "notes": ["refused: nothing approved"],
            }
        manager = approved_manager(wanted, [str(item) for item in confirm if str(item)])
        manager.should_stop = should_stop
        if skip_protected:
            manager.skip_protected_paths = (
                str(home_path / "Downloads"),
                str(home_path / "Desktop"),
                str(home_path / "Documents"),
            )
        report = manager.clean().to_dict()
        # 走废纸篓时内核不把字节算作"已释放"（它们还在 .Trash 里），所以 actual_bytes 是 0。
        # 但界面必须能说"可恢复 N"——否则完成页又变成"可恢复 0 B"，用户以为没清掉。
        # 这里按"已移入废纸篓"的语义补上字节数：可恢复 = 移走的量，释放仍要等清空废纸篓。
        for item in report.get("plan_items") or []:
            if str(item.get("status")) == "cleaned" and not int(item.get("actual_bytes") or 0):
                item["actual_bytes"] = int(item.get("estimated_bytes") or 0)
        report["notes"] = list(report.get("notes") or []) + [
            "files were moved to Trash: recoverable until the Trash is emptied"
        ]
        if manager.cancelled:
            # 取消后：已移走的不回滚，剩下保持 "planned"。把账如实交出去。
            remaining = [
                str(item.get("target_id"))
                for item in report.get("plan_items") or []
                if str(item.get("status")) in {"planned", "ready"}
            ]
            report["cancelled"] = True
            report["remaining"] = remaining
            report["notes"].append(f"cancelled: {len(remaining)} targets not processed")
        return report

    def uninstall_plan(*, app_path: str, bundle_id: str = "", app_name: str = "") -> dict[str, Any]:
        identity = read_app_identity(app_path)
        plan = build_plan(
            {
                "path": app_path,
                "bundle_id": bundle_id or identity.get("bundle_id", ""),
                "name": app_name or identity.get("name", ""),
                "home": str(home_path),
            },
            home=home_path,
        )
        # 由 Homebrew cask 装的 app：预览页要提示改用 brew 卸载（否则 brew 记录与磁盘不一致）。
        plan["cask"] = cask_app_map().get(str(app_path), "")
        return plan

    def uninstall_apply(
        *, plan: dict[str, Any], ids: list[str] | None, should_stop: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """执行卸载。

        `ids=None` 表示"全部用户域项"（命令行默认）；`ids=[]` 表示**用户什么都没勾**，
        必须原样传下去让 `apply_plan` 拒绝 —— 曾经写成 `list(ids) or None`，
        于是"全不勾"被当成"全选"，点一下卸载就把所有残留都搬走了（2026-10-19 复查发现）。
        """
        selected = None if ids is None else [str(item) for item in ids]
        return apply_plan(plan, home=home_path, selected_ids=selected, dry_run=dry_run,
                          should_stop=should_stop)

    def updates_refresh() -> dict[str, Any]:
        return updates_report(state_root=state_path, force=True)

    def updates_check(force: bool = False) -> dict[str, Any]:
        """并行四段检查 + 120s 缓存（2026-12-17）。

        实测（本机）：discover 9.6s + sparkle 6.2s + electron 12.1s + appstore 2.9s，
        原来串行共 27–31s；四段互不依赖 → 并行后 ≈ 最慢一段。
        缓存：来回切页签不重跑；force=True（「重新检查」/⌘R）或过期才重扫。
        """
        if not force:
            cached = _read_updates_check_cache(state_path)
            if cached is not None:
                return cached

        def safe(fn, default):
            try:
                return fn()
            except Exception:  # noqa: BLE001 - 单通道失败不该拖垮整个检查
                return default

        from concurrent.futures import ThreadPoolExecutor

        # Sparkle / Electron / App Store 各自独立通道（detail 见原注释）；
        # 并行跑，各自失败只回退自己的空列表。
        with ThreadPoolExecutor(max_workers=4) as pool:
            base_future = pool.submit(discover_updates)
            channel_futures = {
                # 只把**确认有更新**的标出来（update_available），没更新的在页面上折叠掉。
                "sparkle": pool.submit(safe, lambda: sparkle_check(sparkle_apps(home_path)), []),
                # Electron 应用（自带 app-update.yml）也是独立通道：本机 9 个（2026-10-23 补）。
                "electron": pool.submit(safe, lambda: electron_check(electron_apps(home_path)), []),
                # App Store（免登录通道）：mas 需要登录，这里用 itunes lookup 补上。
                "appstore": pool.submit(safe, lambda: appstore_check(appstore_apps(home_path)), []),
            }
            found = base_future.result()
            for key, future in channel_futures.items():
                found[key] = future.result()

        # 「无法自动检测」依赖前三通道的结果，必须最后串行算。
        found["undetectable"] = safe(lambda: undetectable_apps(home_path, found), [])
        found["checked_at"] = time.time()
        found["cached"] = False
        _write_updates_check_cache(state_path, found)
        return found

    def updates_apply(
        *, ids: list[str], should_stop: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """按页面勾选执行更新。

        **空勾选必须拒绝**：原来 `if not wanted or ...` 让"一个都不勾"变成"全部升级"，
        79 个包会被一口气升掉（2026-10-19 复查发现，与卸载那条同一个病）。
        """
        if not ids:
            return {"status": "refused", "reason": "nothing selected", "groups": []}
        found = discover_updates()
        selected = select_updates(found["items"], ids)
        result = apply_updates(build_upgrade_plan(selected), dry_run=dry_run, should_stop=should_stop)
        # 升级后旧快照不再可信：下次检查必须重扫（否则页面还挂着已升级的条目）。
        _invalidate_updates_check_cache(state_path)
        return result

    return SessionDeps(
        audit=audit,
        plan=plan,
        clean=clean,
        clean_approved=clean,   # clean(approved) 同一实现：无参时 dry-run，带 id 才真执行
        open_trash=lambda: _open_trash(home_path),
        reveal=_reveal,
        open_app_store=_open_app_store,
        open_app=_open_app,
        uninstall_cask=lambda token: uninstall_cask(token),
        app_version=app_version,
        app_icons=lambda paths: icons_for(
            list(paths), (state_path / "app-icons.json") if state_path else None
        ),
        browser_icons=lambda: browser_icons(
            (state_path / "browser-icons.json") if state_path else None
        ),
        large_files=lambda: large_files(home_path),
        trash_paths=lambda paths, **kwargs: trash_paths(home_path, paths, **kwargs),
        system_sizes_cached=lambda: system_sizes_cached(
            (state_path / "system-sizes.json") if state_path else None
        ),
        system_sizes=lambda: system_sizes(
            (state_path / "system-sizes.json") if state_path else None
        ),
        system_trash_paths=lambda paths: system_trash_paths(list(paths)),
        system_sizes_admin=lambda: system_sizes_admin(
            (state_path / "system-sizes.json") if state_path else None
        ),
        sparkle_apps=lambda: sparkle_apps(home_path),
        orphans_scan=lambda: orphan_leftovers(
            home_path, cache_path=(state_path / "launchservices-ids.json") if state_path else None
        ),
        orphans_apply=lambda paths, **kwargs: orphans_clean(home_path, paths, **kwargs),
        # 落地页的"上次清理"也从回执算：`history.json` 没人写，读它永远是空
        # （2026-10-19 发现；现在与「清理历史」页共用同一真相源）。
        history=lambda: _landing_history(home_path, state_path),
        apps=lambda: list_applications(home=home_path),
        skills=list_skills,
        disk=lambda: disk_report(home=home_path),
        system=lambda **kwargs: system_report(**kwargs),
        system_detail=lambda **kwargs: system_detail_report(**kwargs),
        uninstall_plan=uninstall_plan,
        uninstall_apply=uninstall_apply,
        updates_check=updates_check,
        updates_refresh=updates_refresh,
        updates_apply=updates_apply,
    )


def read_manifest(repo_root: Path) -> dict[str, Any]:
    """读仓库根的 `manifest.json`（插件协议的自描述）；坏文件要抛错而不是给默认值。"""
    path = Path(repo_root) / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("id"):
        raise ValueError(f"{path} 缺少 id")
    return data


__all__ = ["build_deps", "history_summary", "list_applications", "read_manifest"]

DEFAULT_SKILL_ROOTS: tuple[str, ...] = (
    "~/.codex/skills",
    "~/.codebuddy/skills",
    "~/.claude/skills",
)


def _display_path(path: Path) -> str:
    """把家目录前缀缩成 `~`（只用于展示）。"""
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text.startswith(home) else text


def _skill_summary(skill_md: Path) -> dict[str, Any]:
    """读 `SKILL.md` 前部的 name/description（frontmatter 优先，缺失退回首个正文行）。"""
    info: dict[str, Any] = {
        "name": skill_md.parent.name,
        "description": "",
        "path": _display_path(skill_md),
        # 显示成 `~/...`：绝对路径对用户没有信息量，还会被样式大写化后更难读。
        "root": _display_path(skill_md.parent.parent),
    }
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info
    in_front = False
    for line in text.splitlines()[:40]:
        stripped = line.strip()
        if stripped == "---":
            in_front = not in_front
            continue
        if in_front and ":" in stripped:
            key, _, value = stripped.partition(":")
            key, value = key.strip().lower(), value.strip().strip('"').strip("'")
            if key == "name" and value:
                info["name"] = value
            elif key == "description" and value:
                info["description"] = value
    if not info["description"]:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith(("#", "---", "|", ">")):
                info["description"] = stripped[:160]
                break
    return info


def list_skills(roots: list[str] | None = None, *, limit: int = 300) -> list[dict[str, Any]]:
    """列出本机可被 agent 调用的 skill（读 `SKILL.md`，只读，不执行）。

    为什么要走"根目录"而不是写死某个仓库：skill 由**客户端的根**决定（codex / codebuddy / claude），
    同一台机器上可能装在不同地方；用 `MACCLEANER_SKILL_ROOTS` 还能临时加别的根（冒号分隔）。
    """
    candidates: list[str] = list(roots or [])
    if not candidates:
        env_roots = os.environ.get("MACCLEANER_SKILL_ROOTS", "")
        candidates = [part for part in env_roots.split(":") if part.strip()] or list(DEFAULT_SKILL_ROOTS)
    skills: list[dict[str, Any]] = []
    for raw in candidates:
        root = Path(os.path.expanduser(str(raw)))
        if not root.is_dir():
            continue
        try:
            found = sorted(root.rglob("SKILL.md"))
        except OSError:
            continue
        for skill_md in found:
            if ".git" in skill_md.parts:
                continue
            skills.append(_skill_summary(skill_md))
            if len(skills) >= limit:
                return skills
    skills = sorted(skills, key=lambda item: (str(item["root"]), str(item["name"]).lower()))
    return _with_self(skills)


def _with_self(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把**本工具自己**放到列表最前（并标 `root=本工具`）。

    它通常不在那三个 skill 根下（它是独立安装的插件），如果不主动加进去，
    用户在"本机全部 skill"里反而找不到正在用的这一个。
    """
    repo_root = Path(__file__).resolve().parents[2]
    own = repo_root / "SKILL.md"
    if not own.is_file():
        return skills
    entry = _skill_summary(own)
    entry["root"] = "本工具"
    entry["name"] = entry.get("name") or "Mac Cleaner"
    return [entry, *skills]
