"""并发扫描的 TDD 契约（任务 B）。

第一性原理：tree_stats 逐文件 stat 是 I/O 密集，GIL 在 I/O 时释放 → 线程池有效。
不可妥协：并发版结果必须在数值上逐字段等于串行版；权限错误/符号链接语义不变。
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from maccleaner.core_models import tree_stats, tree_stats_parallel

NUMERIC_KEYS = (
    "total_bytes", "eligible_bytes", "total_files", "eligible_files",
    "newest_mtime", "oldest_mtime",
)


def _build_tree(root: Path, *, subdirs: int = 4, files_each: int = 12) -> None:
    root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for d in range(subdirs):
        sub = root / f"sub_{d}"
        sub.mkdir()
        for f in range(files_each):
            p = sub / f"file_{f}.bin"
            p.write_bytes(b"x" * 64)
            old = now - (10_000 if f % 2 == 0 else 0)
            os.utime(p, (old, old))
    # 一个符号链接，验证不跟随
    (root / "link").symlink_to(root / "sub_0", target_is_directory=True)


class ParallelEqualsSerialTests(unittest.TestCase):
    def test_nested_tree_numeric_fields_match(self) -> None:
        with tempfile.TemporaryDirectory(prefix="par-eq-") as tmp:
            root = Path(tmp) / "cache"
            _build_tree(root)
            cutoff = time.time() - 100
            serial = tree_stats(root, cutoff_ts=cutoff)
            parallel = tree_stats_parallel(root, cutoff_ts=cutoff, max_workers=4)
            for key in NUMERIC_KEYS:
                self.assertEqual(serial[key], parallel[key], f"{key} 不一致")
            self.assertEqual(serial["exists"], parallel["exists"])
            self.assertEqual(
                sorted(serial["existing_paths"]), sorted(parallel["existing_paths"]),
                "路径集合必须相同（顺序无关）",
            )

    def test_cutoff_respected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="par-cutoff-") as tmp:
            root = Path(tmp) / "cache"
            _build_tree(root)
            serial = tree_stats(root, cutoff_ts=time.time() - 100)
            parallel = tree_stats_parallel(root, cutoff_ts=time.time() - 100, max_workers=2)
            # 一半文件是旧的：eligible_files 应为 total_files 的一半左右
            self.assertGreater(serial["eligible_files"], 0)
            self.assertEqual(serial["eligible_files"], parallel["eligible_files"])

    def test_missing_root_matches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="par-missing-") as tmp:
            root = Path(tmp) / "nope"
            serial = tree_stats(root, cutoff_ts=None)
            parallel = tree_stats_parallel(root, cutoff_ts=None, max_workers=2)
            self.assertEqual(serial, parallel)

    def test_deterministic_across_runs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="par-det-") as tmp:
            root = Path(tmp) / "cache"
            _build_tree(root)
            results = [
                tree_stats_parallel(root, cutoff_ts=None, max_workers=4)
                for _ in range(5)
            ]
            first = results[0]
            for r in results[1:]:
                for key in NUMERIC_KEYS:
                    self.assertEqual(first[key], r[key], f"第 {key} 在多次运行间不稳定")


class AuditIntegrationTests(unittest.TestCase):
    def test_audit_parallel_matches_serial(self) -> None:
        """--parallel 开关不改变 audit 报告的业务字段。"""
        import tempfile
        from maccleaner.core import StorageContext, StorageManager

        with tempfile.TemporaryDirectory(prefix="par-audit-") as tmp:
            base = Path(tmp)
            ctx_ser = StorageContext(
                home=base, root=base, days_to_keep=7,
                parallel_scan=False, dry_run=True,
            )
            ctx_par = StorageContext(
                home=base, root=base, days_to_keep=7,
                parallel_scan=True, scan_workers=4, dry_run=True,
            )
            ser = StorageManager(ctx_ser).audit().to_dict()
            par = StorageManager(ctx_par).audit().to_dict()
            for key in ("estimated_reclaimed_bytes", "before_total_bytes", "top_consumers", "plan_items"):
                self.assertEqual(ser[key], par[key], f"audit 字段 {key} 在并发下不一致")


if __name__ == "__main__":
    unittest.main()
