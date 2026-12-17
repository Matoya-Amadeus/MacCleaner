"""更新检查（updates_check）的并发与缓存契约（2026-12-17）。

第一性原理：
- 四段检查（brew/mas/npm/rustup、sparkle、electron、appstore）互不依赖 → 可并行；
  实测串行 31s，最慢的 electron 拖全局。
- 每次进「更新」页都重扫 30s 不可接受 → TTL 缓存（120s）。
- 但必须诚实：apply 之后、用户点「重新检查」时，绝不能拿旧结果。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import maccleaner.deps as deps_mod


def _make_deps(tmp: str):
    home = Path(tmp) / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = Path(tmp) / "state"
    state.mkdir(parents=True, exist_ok=True)
    return deps_mod.build_deps(home=home, root=home, state_root=state)


class _StagePatches:
    """把五段检查换成可控假实现，记录调用顺序/次数。"""

    def __init__(self, *, sleep: float = 0.0, calls: list[str]):
        self.sleep = sleep
        self.calls = calls
        self.patches = []

    def _fn(self, name: str, value):
        def fn(*args, **kwargs):
            self.calls.append(name)
            if self.sleep:
                time.sleep(self.sleep)
            return value
        return fn

    def __enter__(self):
        self.patches = [
            mock.patch.object(deps_mod, "discover_updates",
                              self._fn("discover", {"items": [{"name": "aom"}], "count": 1, "notes": [], "scope": "scope"})),
            mock.patch.object(deps_mod, "sparkle_check", self._fn("sparkle", [{"name": "S", "update_available": True}])),
            mock.patch.object(deps_mod, "sparkle_apps", lambda _home: []),
            mock.patch.object(deps_mod, "electron_check", self._fn("electron", [{"name": "E", "update_available": True}])),
            mock.patch.object(deps_mod, "electron_apps", lambda _home: []),
            mock.patch.object(deps_mod, "appstore_check", self._fn("appstore", [{"name": "A", "update_available": True}])),
            mock.patch.object(deps_mod, "appstore_apps", lambda _home: []),
            mock.patch.object(deps_mod, "undetectable_apps", self._fn("undetectable", [{"name": "U"}])),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


class ParallelStageTests(unittest.TestCase):
    def test_stages_overlap_instead_of_serial(self) -> None:
        """四段各 0.3s：串行 >=1.2s，并发应 <0.9s。"""
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-par-") as tmp:
            deps = _make_deps(tmp)
            with _StagePatches(sleep=0.3, calls=calls):
                start = time.time()
                deps.updates_check()
                elapsed = time.time() - start
        self.assertLess(elapsed, 0.9, f"并发未生效？耗时 {elapsed:.2f}s（串行应 >=1.2s）")
        for name in ("discover", "sparkle", "electron", "appstore", "undetectable"):
            self.assertIn(name, calls, f"阶段 {name} 没有被执行")

    def test_merge_preserves_all_channel_fields(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-merge-") as tmp:
            deps = _make_deps(tmp)
            with _StagePatches(calls=calls):
                found = deps.updates_check()
        self.assertEqual(found["items"], [{"name": "aom"}])
        self.assertEqual(found["sparkle"], [{"name": "S", "update_available": True}])
        self.assertEqual(found["electron"], [{"name": "E", "update_available": True}])
        self.assertEqual(found["appstore"], [{"name": "A", "update_available": True}])
        self.assertEqual(found["undetectable"], [{"name": "U"}])
        self.assertEqual(found["scope"], "scope")
        self.assertIsInstance(found["checked_at"], float)

    def test_stage_exception_isolated_to_its_channel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="upd-err-") as tmp:
            deps = _make_deps(tmp)
            with mock.patch.object(deps_mod, "discover_updates",
                                   return_value={"items": [], "count": 0, "notes": [], "scope": "s"}), \
                 mock.patch.object(deps_mod, "sparkle_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "sparkle_check", side_effect=RuntimeError("boom")), \
                 mock.patch.object(deps_mod, "electron_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "electron_check", return_value=[]), \
                 mock.patch.object(deps_mod, "appstore_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "appstore_check", return_value=[]), \
                 mock.patch.object(deps_mod, "undetectable_apps", lambda _h, _f: []):
                found = deps.updates_check()
        self.assertEqual(found["sparkle"], [])
        self.assertEqual(found["electron"], [])

    def test_undetectable_runs_after_channels_and_sees_them(self) -> None:
        seen_keys: list[str] = []

        def fake_undetectable(_home, found):
            seen_keys.extend(k for k in ("sparkle", "electron", "appstore") if k in found)
            return []

        with tempfile.TemporaryDirectory(prefix="upd-und-") as tmp:
            deps = _make_deps(tmp)
            with mock.patch.object(deps_mod, "discover_updates",
                                   return_value={"items": [], "count": 0, "notes": [], "scope": "s"}), \
                 mock.patch.object(deps_mod, "sparkle_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "sparkle_check", return_value=[]), \
                 mock.patch.object(deps_mod, "electron_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "electron_check", return_value=[]), \
                 mock.patch.object(deps_mod, "appstore_apps", lambda _h: []), \
                 mock.patch.object(deps_mod, "appstore_check", return_value=[]), \
                 mock.patch.object(deps_mod, "undetectable_apps", side_effect=fake_undetectable):
                deps.updates_check()
        self.assertEqual(seen_keys, ["sparkle", "electron", "appstore"])


class CheckCacheTests(unittest.TestCase):
    def test_cache_hit_skips_second_scan(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-cache-") as tmp:
            deps = _make_deps(tmp)
            with _StagePatches(calls=calls):
                first = deps.updates_check()
                n_after_first = calls.count("discover")
                second = deps.updates_check()
                self.assertEqual(calls.count("discover"), n_after_first, "命中缓存时不应再扫描")
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["items"], first["items"])

    def test_cache_survives_process_restart(self) -> None:
        """新 build_deps 实例（同样 state_root）应能读到磁盘缓存。"""
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-cache-restart-") as tmp:
            with _StagePatches(calls=calls):
                _make_deps(tmp).updates_check()
                before = calls.count("discover")
                second = _make_deps(tmp).updates_check()
                after = calls.count("discover")
        self.assertEqual(before, 1)
        self.assertEqual(after, 1, "重启后应读磁盘缓存，不重扫")
        self.assertTrue(second["cached"])

    def test_force_bypasses_cache(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-force-") as tmp:
            deps = _make_deps(tmp)
            with _StagePatches(calls=calls):
                deps.updates_check()
                before = calls.count("discover")
                forced = deps.updates_check(force=True)
                after = calls.count("discover")
        self.assertEqual(after, before + 1, "force=True 必须重扫")
        self.assertFalse(forced["cached"])

    def test_cache_expires_after_ttl(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-ttl-") as tmp:
            deps = _make_deps(tmp)
            with mock.patch.object(deps_mod, "UPDATES_CHECK_TTL_SECONDS", 0), _StagePatches(calls=calls):
                deps.updates_check()
                before = calls.count("discover")
                deps.updates_check()
                after = calls.count("discover")
        self.assertEqual(after, before + 1, "TTL 过期必须重扫")

    def test_apply_invalidates_cache(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="upd-apply-") as tmp:
            deps = _make_deps(tmp)
            with _StagePatches(calls=calls):
                deps.updates_check()
                with mock.patch.object(deps_mod, "select_updates", side_effect=lambda items, ids: items), \
                     mock.patch.object(deps_mod, "build_upgrade_plan", return_value={"groups": []}), \
                     mock.patch.object(deps_mod, "apply_updates", return_value={"status": "applied", "groups": []}):
                    result = deps.updates_apply(ids=["aom"])
                self.assertEqual(result["status"], "applied")
                before = calls.count("discover")
                after_apply = deps.updates_check()
                after = calls.count("discover")
        self.assertEqual(after, before + 1, "apply 后缓存必须失效，下次检查要重扫")
        self.assertFalse(after_apply["cached"])


class ProtocolForcePassthroughTests(unittest.TestCase):
    def test_without_force_keeps_legacy_zero_arg_fake_working(self) -> None:
        from maccleaner.core_service import CoreService
        from maccleaner.deps import SessionDeps

        def check():  # 旧的无参 fake（如 test_protocol）必须照常工作
            return {"items": [], "checked_at": 5.0, "cached": True}

        final = CoreService(SessionDeps(audit=lambda: {}, plan=lambda: {}, clean=lambda: {}, updates_check=check)).dispatch(
            {"id": "1", "cmd": "updates.list"}
        )[-1]
        self.assertTrue(final["ok"])
        self.assertTrue(final["data"]["cached"])
        self.assertEqual(final["data"]["checked_at"], 5.0)

    def test_force_arg_reaches_updates_check(self) -> None:
        from maccleaner.core_service import CoreService
        from maccleaner.deps import SessionDeps

        seen: list[bool] = []

        def check(force=False):
            seen.append(force)
            return {"items": [], "checked_at": 9.0, "cached": not force}

        final = CoreService(SessionDeps(audit=lambda: {}, plan=lambda: {}, clean=lambda: {}, updates_check=check)).dispatch(
            {"id": "1", "cmd": "updates.list", "args": {"force": True}}
        )[-1]
        self.assertEqual(seen, [True])
        self.assertFalse(final["data"]["cached"])


if __name__ == "__main__":
    unittest.main()
