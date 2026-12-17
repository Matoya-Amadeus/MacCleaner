"""类型注解门禁（任务 C）。

第一性原理：注解是写给静态分析器的契约；MCP 入口缺返回类型会让调用方
无法静态校验。mcp 是可选依赖，不能顶层 import FastMCP，用 Any 即可。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "maccleaner"
TARGETS = ("mcp_server.py", "leftover_rules.py", "view_models.py", "i18n.py")


def _functions(path: Path) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name: n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef)
    }


class ReturnAnnotationGate(unittest.TestCase):
    def test_mcp_entry_points_have_return_annotations(self) -> None:
        funcs = _functions(SRC / "mcp_server.py")
        for name in ("_load_fast_mcp", "build_mcp_server"):
            self.assertIn(name, funcs)
            self.assertIsNotNone(
                funcs[name].returns,
                f"{name} 缺返回注解，MCP 入口无法静态校验",
            )

    def test_no_missing_return_annotations_in_targets(self) -> None:
        for filename in TARGETS:
            funcs = _functions(SRC / filename)
            missing = [name for name, fn in funcs.items() if fn.returns is None]
            self.assertEqual(missing, [], f"{filename} 存在无返回注解函数: {missing}")


class ArgAnnotationGate(unittest.TestCase):
    def test_no_missing_arg_annotations_in_targets(self) -> None:
        for filename in TARGETS:
            missing: list[str] = []
            for name, fn in _functions(SRC / filename).items():
                for arg in fn.args.args + fn.args.kwonlyargs:
                    if arg.arg in ("self", "cls"):
                        continue
                    if arg.annotation is None:
                        missing.append(f"{name}.{arg.arg}")
            self.assertEqual(missing, [], f"{filename} 存在无注解参数: {missing}")


if __name__ == "__main__":
    unittest.main()
