"""core_cli 入口契约（2026-12-17 补测）。

`maccleaner-core` 是 App / agent 调内核的唯一入口。重点钉住：
- --version / --list-commands / mcp --print-config 的输出契约；
- `--install-config` 没有 `--yes` **绝不能写客户端配置**（AGENTS.md 硬要求）；
- `serve --stdio` 的参数映射与退出码。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import maccleaner.core_cli as core_cli


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = core_cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class InformationalEntryTests(unittest.TestCase):
    def test_version_prints_version_and_protocol(self) -> None:
        code, out, _ = _run(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("maccleaner-core", out)
        self.assertIn("protocol", out)

    def test_list_commands_prints_command_map(self) -> None:
        code, out, _ = _run(["--list-commands"])
        self.assertEqual(code, 0)
        commands = json.loads(out)
        for name in ("ping", "scan", "clean", "updates.list", "uninstall.plan"):
            self.assertIn(name, commands, f"命令表缺 {name}")


class McpConfigEntryTests(unittest.TestCase):
    def test_print_config_prints_snippet_json(self) -> None:
        with mock.patch("maccleaner.mcp_config.print_config", return_value="SNIPPET") as spy:
            code, out, _ = _run(["mcp", "--print-config", "codex"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"snippet": "SNIPPET"})
        spy.assert_called_once_with("codex")

    def test_install_config_without_yes_refuses_and_never_writes(self) -> None:
        with mock.patch("maccleaner.mcp_config.install") as install:
            code, out, _ = _run(["mcp", "--install-config", "claude"])
        self.assertEqual(code, 2)
        install.assert_not_called()
        self.assertIn("--yes", out)

    def test_install_config_with_yes_calls_install(self) -> None:
        with mock.patch("maccleaner.mcp_config.install", return_value={"written": True}) as install:
            code, out, _ = _run(["mcp", "--install-config", "claude", "--yes"])
        self.assertEqual(code, 0)
        install.assert_called_once_with("claude")
        self.assertEqual(json.loads(out), {"written": True})

    def test_plain_mcp_runs_mcp_server(self) -> None:
        with mock.patch("maccleaner.mcp_server.main", return_value=0) as server_main:
            code, _, _ = _run(["mcp"])
        self.assertEqual(code, 0)
        server_main.assert_called_once_with()


class ServeEntryTests(unittest.TestCase):
    def test_serve_without_stdio_prints_help_and_exits_2(self) -> None:
        code, _, err = _run(["serve"])
        self.assertEqual(code, 2)
        self.assertIn("usage", err.lower())

    def test_no_command_prints_help_and_exits_2(self) -> None:
        code, _, err = _run([])
        self.assertEqual(code, 2)
        self.assertIn("usage", err.lower())

    def test_serve_stdio_builds_deps_and_calls_serve(self) -> None:
        with tempfile.TemporaryDirectory(prefix="corecli-") as tmp:
            sentinel = object()
            with mock.patch.object(core_cli, "build_deps", return_value=sentinel) as build, \
                 mock.patch.object(core_cli, "serve_stdio", return_value=0) as serve:
                # 全局参数（--home 等）放在子命令 serve 之前（App 的传法）。
                code, _, _ = _run([
                    "--home", tmp, "--root", tmp, "--state-root", tmp, "serve", "--stdio"
                ])
        self.assertEqual(code, 0)
        kwargs = build.call_args.kwargs
        self.assertEqual(kwargs["home"], Path(tmp).expanduser())
        self.assertEqual(kwargs["root"], Path(tmp).expanduser())
        self.assertEqual(kwargs["state_root"], Path(tmp).expanduser())
        serve.assert_called_once()
        self.assertIs(serve.call_args.args[0], sentinel)
        self.assertEqual(serve.call_args.kwargs["home"], tmp)

    def test_serve_stdio_defaults_root_to_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="corecli-home-") as tmp:
            with mock.patch.object(Path, "home", return_value=Path(tmp)), \
                 mock.patch.object(core_cli, "build_deps", return_value=object()) as build, \
                 mock.patch.object(core_cli, "serve_stdio", return_value=0):
                code, _, _ = _run(["serve", "--stdio"])
        self.assertEqual(code, 0)
        kwargs = build.call_args.kwargs
        self.assertEqual(kwargs["home"], Path(tmp))
        self.assertEqual(kwargs["root"], Path(tmp))
        self.assertIsNone(kwargs["state_root"])


if __name__ == "__main__":
    unittest.main()
