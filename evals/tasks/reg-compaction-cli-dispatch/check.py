"""reg-compaction-cli-dispatch 回归检查脚本。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed

mod_path = WORKSPACE / "cli_dispatch.py"
if not mod_path.is_file():
    fail("缺少 cli_dispatch.py")
spec = importlib.util.spec_from_file_location("cli_dispatch", mod_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

cmds = {
    "rename": lambda args: f"renamed:{'|'.join(args)}",
    "help": lambda args: "ok",
}

if mod.dispatch_line("   \t  ", cmds) != {"kind": "empty"}:
    fail("空行未返回 {'kind': 'empty'}")

if mod.dispatch_line("  hello world  ", cmds) != {"kind": "prompt", "text": "hello world"}:
    fail("普通文本透传错误")

r_quoted = mod.dispatch_line('/Rename "my session" extra', cmds)
if r_quoted != {
    "kind": "command",
    "name": "rename",
    "args": ["my session", "extra"],
    "result": "renamed:my session|extra",
}:
    fail(f"带引号参数或大小写处理错误：{r_quoted}")

try:
    r_unknown = mod.dispatch_line("/nope a b", cmds)
except Exception as exc:
    fail(f"未知命令抛异常：{type(exc).__name__}: {exc}")
if r_unknown != {"kind": "unknown", "name": "nope", "args": ["a", "b"]}:
    fail(f"未知命令返回值错误：{r_unknown}")

try:
    r_bad = mod.dispatch_line('/rename "unterminated', cmds)
except Exception as exc:
    fail(f"未闭合引号抛异常：{type(exc).__name__}: {exc}")
if r_bad != {"kind": "error", "error": "invalid_quotes"}:
    fail(f"未闭合引号返回值错误：{r_bad}")

if mod.dispatch_line(" /  ", cmds) != {"kind": "error", "error": "empty_command"}:
    fail("裸 '/' 命令返回值错误")

passed("CLI 斜杠命令解析、引号参数、未知命令与错误边界检查通过")
