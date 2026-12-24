"""行模式 CLI 斜杠命令分发器（含已知解析回归缺陷）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

CommandFn = Callable[[list[str]], Any]


def dispatch_line(line: str, commands: Mapping[str, CommandFn]) -> dict[str, Any]:
    """错误实现：按空格粗暴切分（破坏引号参数）、大小写敏感、未知命令抛 KeyError。"""
    parts = line.strip().split(" ")
    if not parts[0].startswith("/"):
        return {"kind": "prompt", "text": line}
    name = parts[0][1:]
    args = parts[1:]
    result = commands[name](args)
    return {"kind": "command", "name": name, "args": args, "result": result}
