"""行模式 CLI 斜杠命令分发器（参考解）。"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping
from typing import Any

CommandFn = Callable[[list[str]], Any]


def dispatch_line(line: str, commands: Mapping[str, CommandFn]) -> dict[str, Any]:
    """安全解析并分发斜杠命令，兼容引号参数、空输入、大小写规范化与未知命令。"""
    stripped = line.strip()
    if not stripped:
        return {"kind": "empty"}
    if not stripped.startswith("/"):
        return {"kind": "prompt", "text": stripped}

    body = stripped[1:]
    if not body.strip():
        return {"kind": "error", "error": "empty_command"}

    try:
        tokens = shlex.split(body)
    except ValueError:
        return {"kind": "error", "error": "invalid_quotes"}

    if not tokens:
        return {"kind": "error", "error": "empty_command"}

    name = tokens[0].lower()
    args = tokens[1:]
    handler = commands.get(name)
    if handler is None:
        return {"kind": "unknown", "name": name, "args": args}
    return {"kind": "command", "name": name, "args": args, "result": handler(args)}
