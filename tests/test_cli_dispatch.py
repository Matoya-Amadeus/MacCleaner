"""CLI 参数映射与命令分发契约（2026-12-17 补测）。

- `_context_from_args`：命令行 flag → StorageContext 字段的逐项映射。
  漏写一行映射（如 --parallel 没进 parallel_scan）会让开关静默失效。
- `main()`：命令分发、输出格式、退出码。

用 fake StorageManager 与 mock，不跑真扫描、不碰用户目录。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import maccleaner.cli as cli
from maccleaner.core import ExplicitPlanRequiredError


def _parse(argv: list[str]):
    parser = cli.build_parser()
    return parser.parse_args(argv)


class ContextMappingTests(unittest.TestCase):
    def test_new_optimization_flags_map_to_context(self) -> None:
        with tempfile.TemporaryDirectory(prefix="climap-") as tmp:
            args = _parse([
                "audit",
                "--use-cache", "--refresh", "--cache-ttl", "77",
                "--parallel", "--workers", "8",
                "--days-to-keep", "3", "--include-system",
                "--confirm-targets", "a, b", "--approved-targets", "c",
                "--require-zero-hit", "x,y", "--require-zero-hit", "z",
                "--home", tmp, "--root", tmp, "--state-root", tmp,
            ])
            ctx = cli._context_from_args(args)
        self.assertTrue(ctx.use_cache, "--use-cache 没映射到 use_cache")
        self.assertTrue(ctx.cache_refresh, "--refresh 没映射到 cache_refresh")
        self.assertEqual(ctx.cache_ttl_seconds, 77, "--cache-ttl 没映射")
        self.assertTrue(ctx.parallel_scan, "--parallel 没映射到 parallel_scan")
        self.assertEqual(ctx.scan_workers, 8, "--workers 没映射")
        self.assertEqual(ctx.days_to_keep, 3)
        self.assertTrue(ctx.include_system)
        self.assertEqual(ctx.confirm_targets, frozenset({"a", "b"}))
        self.assertEqual(ctx.approved_targets, frozenset({"c"}))
        self.assertEqual(ctx.require_zero_hit, ("x", "y", "z"))

    def test_defaults_are_backward_compatible(self) -> None:
        args = _parse(["audit"])
        ctx = cli._context_from_args(args)
        self.assertFalse(ctx.use_cache)
        self.assertFalse(ctx.cache_refresh)
        self.assertEqual(ctx.cache_ttl_seconds, 300)
        self.assertFalse(ctx.parallel_scan)
        self.assertEqual(ctx.scan_workers, 4)
        self.assertEqual(ctx.days_to_keep, 7)

    def test_dry_run_implied_for_read_only_commands(self) -> None:
        for argv in (["audit"], ["plan"], ["trace", "--path", "/x", "--keyword", "k"]):
            ctx = cli._context_from_args(_parse(argv))
            self.assertTrue(ctx.dry_run, f"{argv[0]} 必须强制 dry_run")

    def test_clean_flags_control_apply_and_dry_run(self) -> None:
        ctx_apply = cli._context_from_args(_parse(["clean", "--apply", "--yes"]))
        self.assertTrue(ctx_apply.apply)
        self.assertTrue(ctx_apply.yes)
        self.assertFalse(ctx_apply.dry_run)

        ctx_dry = cli._context_from_args(_parse(["clean", "--dry-run"]))
        self.assertTrue(ctx_dry.dry_run)
        self.assertFalse(ctx_dry.apply)


class _FakeReport:
    def __init__(self, payload: dict):
        self.payload = payload

    def to_dict(self) -> dict:
        return self.payload


class _FakeManager:
    def __init__(self, calls: list[str], report: _FakeReport | None = None,
                 trace_report: _FakeReport | None = None, error: Exception | None = None):
        self.calls = calls
        self._report = report or _FakeReport({"mode": "fake"})
        self._trace_report = trace_report or _FakeReport({"findings": []})
        self._error = error

    def _hit(self, name: str):
        self.calls.append(name)
        if self._error is not None:
            raise self._error
        return self._report

    def audit(self):
        return self._hit("audit")

    def plan(self):
        return self._hit("plan")

    def clean(self):
        return self._hit("clean")

    def trace(self, target_path, keyword):
        self.calls.append("trace")
        return self._trace_report


def _run(argv: list[str], manager: _FakeManager) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(cli, "StorageManager", return_value=manager):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class MainDispatchTests(unittest.TestCase):
    def test_audit_json_prints_report(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "audit", "n": 1}))
        code, out, _ = _run(["audit", "--json"], mgr)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"mode": "audit", "n": 1})
        self.assertEqual(mgr.calls, ["audit"])

    def test_plan_json_calls_plan(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "plan"}))
        code, out, _ = _run(["plan", "--json"], mgr)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"mode": "plan"})
        self.assertEqual(mgr.calls, ["plan"])

    def test_clean_with_apply_calls_clean(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "clean"}))
        code, out, _ = _run(["clean", "--apply", "--yes", "--json"], mgr)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"mode": "clean"})
        self.assertEqual(mgr.calls, ["clean"])

    def test_clean_without_apply_is_read_only_audit(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "audit"}))
        code, _, _ = _run(["clean", "--json"], mgr)
        self.assertEqual(code, 0)
        self.assertEqual(mgr.calls, ["audit"], "不带 --apply 的 clean 不得执行清理")

    def test_trace_json_calls_trace_with_path_and_keyword(self) -> None:
        mgr = _FakeManager([], trace_report=_FakeReport({"findings": [{"x": 1}]}))
        code, out, _ = _run(
            ["trace", "--path", "/tmp/x", "--keyword", "regen", "--json"], mgr
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"findings": [{"x": 1}]})
        self.assertEqual(mgr.calls, ["trace"])

    def test_explicit_plan_error_exits_2(self) -> None:
        mgr = _FakeManager([], error=ExplicitPlanRequiredError("need plan_id"))
        code, out, err = _run(["audit"], mgr)
        self.assertEqual(code, 2)
        self.assertIn("need plan_id", err)
        self.assertEqual(out, "")


class ErrorPathTests(unittest.TestCase):
    def test_uninstall_without_app_path_exits_2(self) -> None:
        mgr = _FakeManager([])
        code, _, err = _run(["uninstall"], mgr)
        self.assertEqual(code, 2)
        self.assertIn("--app-path", err)

    def test_updates_only_with_no_match_exits_2(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.updates.discover_updates", return_value={"items": [{"name": "aom"}]}), \
             mock.patch("maccleaner.updates.select_updates", return_value=[]):
            code, _, err = _run(["updates", "--only", "nonexistent"], mgr)
        self.assertEqual(code, 2)
        self.assertIn("nonexistent", err)

    def test_mcp_install_config_without_yes_exits_2_and_never_writes(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.mcp_config.install") as install:
            code, out, _ = _run(["mcp", "--install-config", "claude"], mgr)
        self.assertEqual(code, 2)
        install.assert_not_called()
        self.assertIn("--yes", out)

    def test_mcp_print_config_outputs_snippet(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.mcp_config.print_config", return_value="SNIP") as show:
            code, out, _ = _run(["mcp", "--print-config", "codex"], mgr)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"snippet": "SNIP"})
        show.assert_called_once_with("codex")

    def test_ui_no_open_prints_app_path(self) -> None:
        mgr = _FakeManager([])
        with mock.patch.object(cli, "_native_app_path", return_value=Path("/Applications/MacCleaner.app")):
            code, out, _ = _run(["ui", "--no-open"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("/Applications/MacCleaner.app", out)

    def test_ui_missing_app_exits_2(self) -> None:
        mgr = _FakeManager([])
        with mock.patch.object(cli, "_native_app_path", return_value=None):
            code, _, err = _run(["ui"], mgr)
        self.assertEqual(code, 2)
        self.assertIn("build_core", err)


class OutputAndCommandBranchTests(unittest.TestCase):
    def test_audit_text_uses_render_text(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "audit"}))
        with mock.patch.object(cli, "render_text", return_value="TEXT"):
            code, out, _ = _run(["audit"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("TEXT", out)

    def test_audit_markdown_uses_render_markdown(self) -> None:
        mgr = _FakeManager([], report=_FakeReport({"mode": "audit"}))
        with mock.patch.object(cli, "render_markdown", return_value="MD"):
            code, out, _ = _run(["audit", "--markdown"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("MD", out)

    def test_trace_text_and_markdown(self) -> None:
        mgr = _FakeManager([], trace_report=_FakeReport({"findings": []}))
        with mock.patch.object(cli, "render_trace_text", return_value="TRACE-TEXT"):
            code, out, _ = _run(["trace", "--path", "/x", "--keyword", "k"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("TRACE-TEXT", out)
        with mock.patch.object(cli, "render_trace_markdown", return_value="TRACE-MD"):
            code, out, _ = _run(
                ["trace", "--path", "/x", "--keyword", "k", "--markdown"], mgr
            )
        self.assertEqual(code, 0)
        self.assertIn("TRACE-MD", out)

    def test_uninstall_json_happy_path(self) -> None:
        mgr = _FakeManager([])
        plan = {"app": {"name": "Demo"}, "items": [{"id": "a", "path": "/x"}], "system_items": []}
        with mock.patch("maccleaner.uninstall.read_app_identity",
                        return_value={"bundle_id": "com.demo", "name": "Demo"}) as ident, \
             mock.patch("maccleaner.uninstall.build_plan", return_value=plan), \
             mock.patch("maccleaner.uninstall.summarize", return_value={"app": {"name": "Demo"}}):
            code, out, _ = _run(
                ["uninstall", "--app-path", "/Applications/Demo.app", "--json"], mgr
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["items"], [{"id": "a", "path": "/x"}])
        ident.assert_called_once_with("/Applications/Demo.app")

    def test_updates_text_happy_path(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.updates.discover_updates",
                        return_value={"items": [{"name": "aom"}], "count": 1}), \
             mock.patch("maccleaner.updates.select_updates", return_value=[{"name": "aom"}]), \
             mock.patch("maccleaner.updates.build_upgrade_plan", return_value={"groups": [], "count": 0}), \
             mock.patch("maccleaner.updates.render_updates_text", return_value="UPDATES-TEXT"):
            code, out, _ = _run(["updates"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("UPDATES-TEXT", out)

    def test_updates_apply_with_empty_plan_exits_2(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.updates.discover_updates", return_value={"items": []}), \
             mock.patch("maccleaner.updates.select_updates", return_value=[]), \
             mock.patch("maccleaner.updates.build_upgrade_plan", return_value={"groups": [], "count": 0}):
            code, _, err = _run(["updates", "--apply"], mgr)
        self.assertEqual(code, 2)
        self.assertIn("没有可升级项", err)

    def test_mcp_install_config_with_yes(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.mcp_config.install", return_value={"written": True}) as install:
            code, out, _ = _run(["mcp", "--install-config", "claude", "--yes"], mgr)
        self.assertEqual(code, 0)
        install.assert_called_once_with("claude")
        self.assertEqual(json.loads(out), {"written": True})

    def test_plain_mcp_runs_server(self) -> None:
        mgr = _FakeManager([])
        with mock.patch("maccleaner.mcp_server.main", return_value=0) as server_main:
            code, _, _ = _run(["mcp"], mgr)
        self.assertEqual(code, 0)
        server_main.assert_called_once_with()

    def test_ui_opens_app_via_popen(self) -> None:
        mgr = _FakeManager([])
        with mock.patch.object(cli, "_native_app_path", return_value=Path("/Applications/MacCleaner.app")), \
             mock.patch("subprocess.Popen") as popen:
            code, out, _ = _run(["ui"], mgr)
        self.assertEqual(code, 0)
        self.assertIn("已打开", out)
        popen.assert_called_once()

    def test_native_app_path_prefers_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cliapp-") as tmp:
            app = Path(tmp) / "MacCleaner.app"
            app.mkdir()
            with mock.patch.dict("os.environ", {"MACCLEANER_APP": str(app)}):
                self.assertEqual(cli._native_app_path(), app.resolve())


class UpdatesApplyAndJsonTests(unittest.TestCase):
    """updates 的 --json / --apply 分支（2026-12-17 补齐）。

    apply_updates 是 mock 掉的：只验分发、参数与输出，不真升级任何东西。
    """

    PLAN = {"groups": [{"command": "brew upgrade aom"}], "count": 1}

    def _run_updates(self, args: list[str], *, apply_result=None):
        mgr = _FakeManager([])
        with mock.patch("maccleaner.updates.discover_updates",
                        return_value={"items": [{"name": "aom"}], "count": 1}), \
             mock.patch("maccleaner.updates.select_updates", return_value=[{"name": "aom"}]), \
             mock.patch("maccleaner.updates.build_upgrade_plan", return_value=self.PLAN), \
             mock.patch("maccleaner.updates.render_updates_text", return_value="TEXT"), \
             mock.patch("maccleaner.updates.apply_updates",
                        return_value=apply_result or {"status": "applied", "groups": []}) as apply_mock:
            code, out, err = _run(args, mgr)
        return code, out, err, apply_mock

    def test_updates_json_payload_without_apply(self) -> None:
        code, out, _, apply_mock = self._run_updates(["updates", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["selected"], 1)
        self.assertEqual(data["commands"], ["brew upgrade aom"])
        self.assertNotIn("applied", data)
        apply_mock.assert_not_called()

    def test_updates_apply_calls_apply_updates(self) -> None:
        code, out, _, apply_mock = self._run_updates(["updates", "--apply"])
        self.assertEqual(code, 0)
        apply_mock.assert_called_once_with(self.PLAN, dry_run=False)
        self.assertIn("TEXT", out)

    def test_updates_apply_json_includes_applied_result(self) -> None:
        applied = {"status": "applied", "groups": []}
        code, out, _, _ = self._run_updates(["updates", "--apply", "--json"], apply_result=applied)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["applied"], applied)
        self.assertEqual(data["commands"], ["brew upgrade aom"])


class UninstallBranchTests(unittest.TestCase):
    PLAN = {"app": {"name": "Demo"}, "items": [{"id": "a", "path": "/x"}], "system_items": []}

    def _run_plan(self, args: list[str], *, plan=None, result=None, admin_result=None):
        plan = plan or self.PLAN
        mgr = _FakeManager([])
        with mock.patch("maccleaner.uninstall.read_app_identity",
                        return_value={"bundle_id": "com.demo", "name": "Demo"}), \
             mock.patch("maccleaner.uninstall.build_plan", return_value=plan), \
             mock.patch("maccleaner.uninstall.render_plan_text", return_value="PLAN-TEXT"), \
             mock.patch("maccleaner.uninstall.summarize",
                        return_value={"app": {"name": "Demo"}}), \
             mock.patch("maccleaner.uninstall.apply_plan",
                        return_value=result or {}) as apply_mock, \
             mock.patch("maccleaner.uninstall.apply_system_leftovers",
                        return_value=admin_result or {"moved": 0}) as admin_mock:
            code, out, err = _run(args, mgr)
        return code, out, err, apply_mock, admin_mock

    def test_plan_text_output(self) -> None:
        code, out, _, _, _ = self._run_plan(["uninstall", "--app-path", "/Applications/Demo.app"])
        self.assertEqual(code, 0)
        self.assertIn("PLAN-TEXT", out)

    def test_apply_json_passes_selected_ids(self) -> None:
        result = {"status": "applied", "moved_count": 2, "skipped": [], "failed_count": 0, "moved": []}
        code, out, _, apply_mock, _ = self._run_plan(
            ["uninstall", "--app-path", "/Applications/Demo.app", "--apply", "--ids", "a, b", "--json"],
            result=result,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), result)
        self.assertEqual(apply_mock.call_args.kwargs["selected_ids"], ["a", "b"])
        self.assertEqual(apply_mock.call_args.args[0], self.PLAN)

    def test_apply_text_output_with_skipped_failed_and_moved(self) -> None:
        result = {
            "status": "applied", "moved_count": 2, "skipped": ["s"], "failed_count": 1,
            "moved": [{"trash_path": "/t/1"}, {"trash_path": "/t/2"}],
        }
        code, out, _, apply_mock, _ = self._run_plan(
            ["uninstall", "--app-path", "/Applications/Demo.app", "--apply"], result=result,
        )
        self.assertEqual(code, 0)
        self.assertIn("移入废纸篓 2 项", out)
        self.assertIn("跳过 1 项", out)
        self.assertIn("失败 1 项", out)
        self.assertIn("-> /t/1", out)
        self.assertIsNone(apply_mock.call_args.kwargs["selected_ids"], "没传 --ids 时是 None（全部）")

    def test_apply_non_success_status_exits_1(self) -> None:
        result = {"status": "refused", "moved_count": 0, "skipped": [], "failed_count": 0, "moved": []}
        code, _, _, _, _ = self._run_plan(
            ["uninstall", "--app-path", "/Applications/Demo.app", "--apply"], result=result
        )
        self.assertEqual(code, 1)

    def test_apply_with_accept_admin_moves_system_leftovers(self) -> None:
        plan = {**self.PLAN, "system_items": [{"path": "/Library/Logs/x"}, {"path": "/Library/Caches/y"}]}
        result = {"status": "applied", "moved_count": 1, "skipped": [], "failed_count": 0, "moved": []}
        code, out, _, _, admin_mock = self._run_plan(
            ["uninstall", "--app-path", "/Applications/Demo.app", "--apply", "--accept-admin", "--json"],
            plan=plan, result=result, admin_result={"moved": 2},
        )
        self.assertEqual(code, 0)
        admin_mock.assert_called_once_with(["/Library/Logs/x", "/Library/Caches/y"])
        self.assertEqual(json.loads(out)["system"], {"moved": 2})


class NativeAppPathFallbackTests(unittest.TestCase):
    def test_returns_none_when_no_candidate_exists(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True), \
             mock.patch.object(Path, "exists", return_value=False):
            self.assertIsNone(cli._native_app_path())


if __name__ == "__main__":
    unittest.main()
