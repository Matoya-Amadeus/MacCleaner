"""mcp_config 的安全契约（2026-12-17 补测）。

这个模块会写用户真实配置文件（~/.claude.json / ~/.codex/config.toml），
所以模块文档里的承诺必须有测试钉住：
- 默认只打印不写盘；
- 写之前备份原文件；
- 幂等：已经配过就跳过；
- 只增 `mac-cleaner` 一个条目，**不碰**其他 server。

所有用例都把 Path.home 指到临时目录、把 shutil.which 置空，
绝不碰真实配置。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import maccleaner.mcp_config as mcp_config


class _TempHome:
    """把 Path.home() 指到临时目录、shutil.which 默认全部没有。"""

    def __init__(self, which_map: dict[str, str] | None = None):
        self._tmp = tempfile.TemporaryDirectory(prefix="mcpcfg-")
        self.home = Path(self._tmp.name)
        self._which_map = which_map or {}

    def __enter__(self):
        self._home_patch = mock.patch.object(Path, "home", return_value=self.home)
        self._which_patch = mock.patch(
            "shutil.which", side_effect=lambda name: self._which_map.get(name)
        )
        self._home_patch.start()
        self._which_patch.start()
        return self.home

    def __exit__(self, *exc):
        self._which_patch.stop()
        self._home_patch.stop()
        self._tmp.cleanup()


class PrintConfigTests(unittest.TestCase):
    def test_claude_snippet_contains_server_and_args(self) -> None:
        text = mcp_config.print_config("claude", "/opt/bin/maccleaner-core")
        data = json.loads(text)
        entry = data["mcpServers"]["mac-cleaner"]
        self.assertEqual(entry["command"], "/opt/bin/maccleaner-core")
        self.assertEqual(entry["args"], ["mcp"])
        self.assertEqual(entry["type"], "stdio")

    def test_codex_snippet_contains_table_and_command(self) -> None:
        text = mcp_config.print_config("codex", "/opt/bin/maccleaner-core")
        self.assertIn("[mcp_servers.mac-cleaner]", text)
        self.assertIn('command = "/opt/bin/maccleaner-core"', text)
        self.assertIn('args = ["mcp"]', text)

    def test_print_is_read_only(self) -> None:
        with _TempHome() as home:
            mcp_config.print_config("claude")
            mcp_config.print_config("codex")
            self.assertEqual(list(home.iterdir()), [], "print_config 不写任何文件")


class InstallClaudeTests(unittest.TestCase):
    def _claude_file(self, home: Path) -> Path:
        return home / ".claude.json"

    def test_creates_config_when_missing(self) -> None:
        with _TempHome() as home:
            result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertTrue(result["written"])
            data = json.loads(self._claude_file(home).read_text(encoding="utf-8"))
            self.assertEqual(
                data["mcpServers"]["mac-cleaner"]["command"], "/opt/bin/maccleaner-core"
            )
            self.assertEqual(result["backup"], "")

    def test_preserves_other_servers_and_fields(self) -> None:
        with _TempHome() as home:
            original = {
                "theme": "dark",
                "mcpServers": {"other": {"command": "/x/other", "args": []}},
            }
            self._claude_file(home).write_text(json.dumps(original), encoding="utf-8")
            result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertTrue(result["written"])
            data = json.loads(self._claude_file(home).read_text(encoding="utf-8"))
            self.assertEqual(data["theme"], "dark", "其它顶层字段必须保留")
            self.assertEqual(
                data["mcpServers"]["other"], {"command": "/x/other", "args": []},
                "其他 server 条目必须原样保留",
            )
            self.assertIn("mac-cleaner", data["mcpServers"])

    def test_idempotent_when_already_configured(self) -> None:
        with _TempHome() as home:
            mcp_config.install_claude("/opt/bin/maccleaner-core")
            before = self._claude_file(home).read_bytes()
            second = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertFalse(second["written"])
            self.assertIn("已经配置过", second["reason"])
            self.assertEqual(self._claude_file(home).read_bytes(), before, "重复安装不应改文件")

    def test_invalid_json_is_not_modified(self) -> None:
        with _TempHome() as home:
            path = self._claude_file(home)
            path.write_text("{not valid json", encoding="utf-8")
            before = path.read_bytes()
            result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertFalse(result["written"])
            self.assertIn("JSON", result["reason"])
            self.assertEqual(path.read_bytes(), before, "非法 JSON 必须原样不动")

    def test_backup_created_when_file_existed(self) -> None:
        with _TempHome() as home:
            self._claude_file(home).write_text("{}", encoding="utf-8")
            result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertTrue(result["backup"])
            backups = list(home.glob(".claude.json.bak-*"))
            self.assertEqual(len(backups), 1, "写之前必须备份原文件")
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "{}")

    def test_uses_claude_cli_when_available(self) -> None:
        with _TempHome(which_map={"claude": "/usr/local/bin/claude"}) as home:
            with mock.patch("subprocess.run") as run:
                run.return_value = mock.Mock(returncode=0)
                result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertTrue(result["written"])
            self.assertEqual(result["how"], "claude mcp add")
            argv = run.call_args[0][0]
            self.assertEqual(
                argv, ["claude", "mcp", "add", "mac-cleaner", "--", "/opt/bin/maccleaner-core", "mcp"]
            )
            self.assertFalse(self._claude_file(home).exists(), "走 CLI 时不该再改文件")

    def test_falls_back_to_file_when_cli_fails(self) -> None:
        with _TempHome(which_map={"claude": "/usr/local/bin/claude"}) as home:
            with mock.patch("subprocess.run") as run:
                run.return_value = mock.Mock(returncode=1)
                result = mcp_config.install_claude("/opt/bin/maccleaner-core")
            self.assertTrue(result["written"])
            self.assertEqual(result["how"], "编辑 ~/.claude.json")
            data = json.loads(self._claude_file(home).read_text(encoding="utf-8"))
            self.assertIn("mac-cleaner", data["mcpServers"])


class InstallCodexTests(unittest.TestCase):
    def _codex_file(self, home: Path) -> Path:
        return home / ".codex" / "config.toml"

    def test_appends_and_preserves_existing_text(self) -> None:
        with _TempHome() as home:
            path = self._codex_file(home)
            path.parent.mkdir(parents=True)
            path.write_text("# my notes\n[other]\nx = 1\n", encoding="utf-8")
            result = mcp_config.install_codex("/opt/bin/maccleaner-core")
            self.assertTrue(result["written"])
            text = path.read_text(encoding="utf-8")
            self.assertIn("# my notes", text, "已有注释/内容必须保留")
            self.assertIn("[other]\nx = 1", text)
            self.assertIn("[mcp_servers.mac-cleaner]", text)
            self.assertIn('command = "/opt/bin/maccleaner-core"', text)
            self.assertTrue(result["backup"])
            self.assertTrue(list((home / ".codex").glob("config.toml.bak-*")))

    def test_idempotent(self) -> None:
        with _TempHome() as home:
            mcp_config.install_codex("/opt/bin/maccleaner-core")
            path = self._codex_file(home)
            before = path.read_bytes()
            second = mcp_config.install_codex("/opt/bin/maccleaner-core")
            self.assertFalse(second["written"])
            self.assertIn("已经配置过", second["reason"])
            self.assertEqual(path.read_bytes(), before)


class DetectAndDispatchTests(unittest.TestCase):
    def test_detect_command_prefers_path(self) -> None:
        with _TempHome(which_map={"maccleaner-core": "/opt/homebrew/bin/maccleaner-core"}):
            self.assertEqual(
                mcp_config.detect_command(), "/opt/homebrew/bin/maccleaner-core"
            )

    def test_detect_command_falls_back_to_name(self) -> None:
        with _TempHome():
            with mock.patch.object(Path, "exists", return_value=False):
                self.assertEqual(mcp_config.detect_command(), "maccleaner-core")

    def test_install_dispatches_by_target(self) -> None:
        with _TempHome() as home:
            codex = mcp_config.install("codex", "/opt/bin/x")
            self.assertEqual(codex["client"], "codex")
            claude = mcp_config.install("claude", "/opt/bin/x")
            self.assertEqual(claude["client"], "claude")

    def test_install_auto_with_only_claude_config(self) -> None:
        with _TempHome() as home:
            (home / ".claude.json").write_text("{}", encoding="utf-8")
            result = mcp_config.install("auto", "/opt/bin/x")
            self.assertEqual(result["client"], "auto")
            self.assertEqual([r["client"] for r in result["results"]], ["claude"])

    def test_install_auto_with_only_codex_dir(self) -> None:
        with _TempHome() as home:
            (home / ".codex").mkdir()
            result = mcp_config.install("auto", "/opt/bin/x")
            self.assertEqual([r["client"] for r in result["results"]], ["codex"])

    def test_install_auto_with_neither_falls_back_to_claude(self) -> None:
        with _TempHome() as home:
            result = mcp_config.install("auto", "/opt/bin/x")
            self.assertEqual([r["client"] for r in result["results"]], ["claude"])
            self.assertTrue((home / ".claude.json").exists())


if __name__ == "__main__":
    unittest.main()
