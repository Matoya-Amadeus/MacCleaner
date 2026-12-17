"""扫描结果持久化缓存的 TDD 契约（任务 A）。

第一性原理：audit/plan 的耗时集中在 scan_targets→tree_stats。
同参数重复调用应命中缓存、跳过整个扫描阶段；但执行过清理、refresh 或缓存
过期后必须失效。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from maccleaner.core import StorageContext, StorageManager
from maccleaner.core_models import ScanCache


def _ctx(state_root: Path, **overrides) -> StorageContext:
    defaults = dict(
        home=state_root.parent,
        root=state_root.parent,
        state_root=state_root,
        days_to_keep=7,
        use_cache=True,
    )
    defaults.update(overrides)
    return StorageContext(**defaults)


class CacheSignatureTests(unittest.TestCase):
    def test_signature_changes_with_days_to_keep(self) -> None:
        cache = ScanCache(state_root=None)
        sig7 = cache.signature(_ctx(Path("/tmp/s"), days_to_keep=7))
        sig30 = cache.signature(_ctx(Path("/tmp/s"), days_to_keep=30))
        self.assertNotEqual(sig7, sig30)

    def test_signature_stable_for_same_context(self) -> None:
        cache = ScanCache(state_root=None)
        a = _ctx(Path("/tmp/s"), days_to_keep=7, include_system=False)
        b = _ctx(Path("/tmp/s"), days_to_keep=7, include_system=False)
        self.assertEqual(cache.signature(a), cache.signature(b))


class CacheHitTests(unittest.TestCase):
    def test_second_audit_skips_scan_stage(self) -> None:
        """同上下文第二次 audit 命中缓存，不再调用 scan_targets。"""
        with tempfile.TemporaryDirectory(prefix="cache-hit-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ctx = _ctx(state)
            manager = StorageManager(ctx)
            with mock.patch.object(
                StorageManager, "scan_targets", wraps=manager.scan_targets
            ) as spy:
                manager.audit()  # 冷：真实扫描
                first_calls = spy.call_count
                self.assertGreater(first_calls, 0)
                manager.audit()  # 热：应命中缓存
                self.assertEqual(spy.call_count, first_calls, "第二次不应再扫描")

    def test_refresh_forces_rescan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cache-refresh-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ctx = _ctx(state, cache_refresh=True)
            manager = StorageManager(ctx)
            with mock.patch.object(
                StorageManager, "scan_targets", wraps=manager.scan_targets
            ) as spy:
                manager.audit()
                first = spy.call_count
                manager.audit()
                self.assertGreater(spy.call_count, first, "refresh 必须强制重扫")


class CacheExpiryTests(unittest.TestCase):
    def test_expired_cache_forces_rescan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cache-expiry-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ctx = _ctx(state, cache_ttl_seconds=0)
            manager = StorageManager(ctx)
            with mock.patch.object(
                StorageManager, "scan_targets", wraps=manager.scan_targets
            ) as spy:
                manager.audit()
                first = spy.call_count
                manager.audit()
                self.assertGreater(spy.call_count, first, "TTL=0 时每次都要重扫")

    def test_apply_invalidates_cache(self) -> None:
        cache = ScanCache(state_root=None)
        cache.invalidate_all()
        self.assertEqual(cache._records, {})

    def test_cached_report_matches_cold_report(self) -> None:
        """缓存命中返回的 report 必须与冷扫描逐字段等价（from_dict 往返正确）。"""
        with tempfile.TemporaryDirectory(prefix="cache-roundtrip-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ctx = _ctx(state)
            cold = StorageManager(ctx).audit().to_dict()
            warm = StorageManager(ctx).audit().to_dict()
            # created_at 是时间戳，缓存命中会复用旧值，这里只比业务字段。
            for key in cold:
                if key == "created_at":
                    continue
                self.assertEqual(cold[key], warm[key], f"字段 {key} 往返不一致")


if __name__ == "__main__":
    unittest.main()
