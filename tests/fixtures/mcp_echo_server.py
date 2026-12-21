"""测试用的最小 MCP stdio 服务器：echo / add / fail 三个工具。"""

from __future__ import annotations

import sys

from mcp.server import MCPServer

server = MCPServer("echo-test")


@server.tool()
def echo(text: str) -> str:
    """原样返回 text。"""
    print(f"echo called: {text}", file=sys.stderr)  # 验证 stderr 不会污染终端
    return text


@server.tool()
def add(a: int, b: int) -> int:
    """返回 a + b。"""
    return a + b


@server.tool()
def fail(reason: str) -> str:
    """总是失败。"""
    raise ValueError(reason)


if __name__ == "__main__":
    server.run()
