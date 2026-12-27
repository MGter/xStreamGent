"""LSP 客户端（分帧、握手、服务器请求）与 lsp_definition / lsp_references 工具。

单元测试用一个假的语言服务器脚本（下面的 FAKE_SERVER，测试时写到临时目录）；
真实 clangd 的集成测试只在 PATH 里有 clangd 时运行。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.lsp.client import LspClient, LspError
from xsgent.agent.lsp.manager import LspManager
from xsgent.agent.lsp.protocol import (
    ProtocolError,
    char_column,
    encode_message,
    path_to_uri,
    read_message,
    uri_to_path,
    utf16_column,
)
from xsgent.agent.lsp.tools import register_lsp_tools
from xsgent.agent.symbols.languages import Language
from xsgent.agent.tools import ToolError, ToolRegistry, build_default_registry

needs_cpp = pytest.mark.skipif(
    not Language("cpp", "C++", (), "cpp", ("tree_sitter", "tree_sitter_cpp")).available(),
    reason="没有安装 xsgent[cpp]",
)

# 假服务器：标识符级的“语义”——definition 返回该名字第一次出现在以 { 结尾的行，
# references 返回所有已打开文档里该名字的出现位置。握手时先发一条通知和一个
# workspace/configuration 请求，检验客户端能正确应答服务器请求。
FAKE_SERVER = r"""
import json
import re
import sys

docs = {}
state = {"config_reply": None, "changes": 0}


def read():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        key, _, value = line.decode("ascii").partition(":")
        headers[key.strip().lower()] = value.strip()
    return json.loads(sys.stdin.buffer.read(int(headers["content-length"])))


def send(message):
    message["jsonrpc"] = "2.0"
    body = json.dumps(message).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: %d\r\nContent-Type: x\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def word_at(uri, line, character):
    text = docs[uri].splitlines()[line]
    for match in re.finditer(r"\w+", text):
        if match.start() <= character <= match.end():
            return match.group()
    return None


def occurrences(word):
    for uri, text in sorted(docs.items()):
        for row, line in enumerate(text.splitlines()):
            for match in re.finditer(r"(?<!\w)%s(?!\w)" % re.escape(word), line):
                yield uri, row, match.start(), line


def loc(uri, row, col, n):
    return {"uri": uri, "range": {"start": {"line": row, "character": col},
                                  "end": {"line": row, "character": col + n}}}


while True:
    msg = read()
    if msg is None:
        break
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        send({"method": "window/logMessage", "params": {"type": 3, "message": "hello"}})
        send({"id": "srv-1", "method": "workspace/configuration",
              "params": {"items": [{}, {}]}})
        state["config_reply"] = read()
        send({"id": mid, "result": {"capabilities": {"definitionProvider": True}}})
    elif method in ("textDocument/didOpen",):
        doc = params["textDocument"]
        docs[doc["uri"]] = doc["text"]
    elif method == "textDocument/didChange":
        docs[params["textDocument"]["uri"]] = params["contentChanges"][-1]["text"]
        state["changes"] += 1
    elif method in ("textDocument/definition", "textDocument/references"):
        pos = params["position"]
        word = word_at(params["textDocument"]["uri"], pos["line"], pos["character"])
        found = [loc(u, r, c, len(word)) for u, r, c, line in occurrences(word or "")
                 if method.endswith("references") or line.rstrip().endswith("{")]
        if method.endswith("definition"):
            found = [{"targetUri": f["uri"], "targetRange": f["range"],
                      "targetSelectionRange": f["range"]} for f in found[:1]]
        send({"id": mid, "result": found})
    elif method == "textDocument/hover":
        pos = params["position"]
        word = word_at(params["textDocument"]["uri"], pos["line"], pos["character"])
        send({"id": mid, "result": {"contents": {"kind": "markdown",
                                                  "value": "hover: " + str(word)}}})
    elif method == "textDocument/rename":
        pos = params["position"]
        word = word_at(params["textDocument"]["uri"], pos["line"], pos["character"])
        changes = {}
        for u, r, c, line in occurrences(word or ""):
            changes.setdefault(u, []).append(
                {"range": loc(u, r, c, len(word))["range"], "newText": params["newName"]})
        send({"id": mid, "result": {"changes": changes}})
    elif method == "workspace/symbol":
        send({"id": mid, "result": [{"name": params["query"], "kind": 12,
                                      "containerName": "ns",
                                      "location": loc(next(iter(docs)), 0, 0, 1)}]})
    elif method == "test/state":
        send({"id": mid, "result": state})
    elif method == "test/fail":
        send({"id": mid, "error": {"code": -32603, "message": "boom"}})
    elif method == "test/crash":
        sys.exit(3)
    elif method == "shutdown":
        send({"id": mid, "result": None})
    elif method == "exit":
        sys.exit(0)
    elif mid is not None:
        send({"id": mid, "error": {"code": -32601, "message": "unknown " + str(method)}})
"""

CPP_MAIN = """
#include "util.h"

int add(int a, int b) {
    return a + b;
}

int main() {
    int x = add(1, 2);
    return add(x, 3);
}
"""


@pytest.fixture
def fake_server(tmp_path: Path) -> list[str]:
    script = tmp_path / "fake_lsp.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    return [sys.executable, str(script)]


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


# ---------------- 协议 ----------------


async def test_framing_roundtrip_with_unicode_and_extra_headers() -> None:
    reader = asyncio.StreamReader()
    first = {"jsonrpc": "2.0", "id": 1, "result": {"text": "中文 ✓"}}
    second = {"jsonrpc": "2.0", "method": "note", "params": None}
    data = encode_message(first)
    # Content-Length 按 UTF-8 字节数计算，而不是字符数
    body = data.split(b"\r\n\r\n", 1)[1]
    assert data.startswith(f"Content-Length: {len(body)}\r\n\r\n".encode())
    assert len(body) > len(body.decode("utf-8"))
    extra = encode_message(second).replace(
        b"\r\n\r\n", b"\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n", 1
    )
    reader.feed_data(data + extra)
    reader.feed_eof()
    assert await read_message(reader) == first
    assert await read_message(reader) == second
    assert await read_message(reader) is None


async def test_framing_errors() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"Content-Length: 5\r\n\r\nnope!")
    reader.feed_eof()
    with pytest.raises(ProtocolError):
        await read_message(reader)
    reader = asyncio.StreamReader()
    reader.feed_data(b"Content-Length: abc\r\n\r\n{}")
    reader.feed_eof()
    with pytest.raises(ProtocolError):
        await read_message(reader)
    truncated = asyncio.StreamReader()
    truncated.feed_data(b"Content-Length: 50\r\n\r\n{}")
    truncated.feed_eof()
    assert await read_message(truncated) is None


def test_uri_and_utf16_columns(tmp_path: Path) -> None:
    path = tmp_path / "空 格.cpp"
    uri = path_to_uri(path)
    assert uri.startswith("file://") and "%20" in uri
    assert uri_to_path(uri) == path.resolve()
    line = "a😀b = 中;"
    assert utf16_column(line, 2) == 3  # 😀 占两个 UTF-16 码元
    assert char_column(line, 3) == 2
    assert char_column(line, utf16_column(line, 6)) == 6


# ---------------- 客户端 ----------------


async def test_client_handshake_requests_and_shutdown(
    tmp_path: Path, fake_server: list[str]
) -> None:
    source = _write(tmp_path, "main.cpp", CPP_MAIN)
    client = LspClient(fake_server, tmp_path, request_timeout=10)
    await client.start()
    try:
        assert client.alive
        assert client.server_capabilities == {"definitionProvider": True}
        state = await client.request("test/state", None)
        # 服务器在握手期间发来的 workspace/configuration 请求得到了按条目数的空结果
        assert state["config_reply"] == {"jsonrpc": "2.0", "id": "srv-1", "result": [None, None]}

        await client.sync_document(source, "cpp")
        await client.sync_document(source, "cpp")  # 内容没变：不重复发送
        # main.cpp 第 9 行（0 起 8）“return add(x, 3);” 里的 add
        found = await client.definition(source, 8, 13)
        assert [(loc.path, loc.line, loc.character) for loc in found] == [(source.resolve(), 2, 4)]
        refs = await client.references(source, 8, 13)
        assert [loc.line for loc in refs] == [2, 7, 8]

        # 文件改了：再次同步时发 didChange
        source.write_text(CPP_MAIN.replace("int main", "\nint main"), encoding="utf-8")
        await client.sync_document(source, "cpp")
        assert (await client.request("test/state", None))["changes"] == 1

        symbols = await client.workspace_symbol("add")
        assert symbols[0][0] == "ns::add"

        with pytest.raises(LspError, match="boom"):
            await client.request("test/fail", None)
    finally:
        await client.shutdown()
    assert not client.alive


async def test_client_reports_crash_and_missing_binary(
    tmp_path: Path, fake_server: list[str]
) -> None:
    client = LspClient(fake_server, tmp_path, request_timeout=10)
    await client.start()
    with pytest.raises(LspError, match="已退出"):
        await client.request("test/crash", None)
    assert not client.alive
    await client.shutdown()

    missing = LspClient([str(tmp_path / "no-such-server")], tmp_path)
    with pytest.raises(LspError, match="无法启动"):
        await missing.start()


async def test_manager_reuses_and_restarts_server(tmp_path: Path, fake_server: list[str]) -> None:
    manager = LspManager(log_dir=tmp_path / "logs")
    try:

        async def ident(client: LspClient) -> int:
            return id(client)

        first = await manager.with_client(fake_server, tmp_path, ident)
        assert await manager.with_client(fake_server, tmp_path, ident) == first
        # 并发调用共用同一次启动
        ids = await asyncio.gather(
            *(manager.with_client(fake_server, tmp_path, ident) for _ in range(3))
        )
        assert set(ids) == {first}

        async def crash(client: LspClient) -> None:
            with pytest.raises(LspError):
                await client.request("test/crash", None)

        await manager.with_client(fake_server, tmp_path, crash)
        # 挂掉之后下一次调用自动重启
        assert await manager.with_client(fake_server, tmp_path, ident) != first
    finally:
        manager.close()
    assert (tmp_path / "logs").is_dir()


# ---------------- 工具 ----------------


def _registry(root: Path, command: list[str], manager: LspManager) -> ToolRegistry:
    registry = ToolRegistry(root)
    assert register_lsp_tools(registry, command=command, manager=manager)
    return registry


async def test_lsp_tools_with_line_and_column(tmp_path: Path, fake_server: list[str]) -> None:
    _write(tmp_path, "src/main.cpp", CPP_MAIN)
    manager = LspManager()
    registry = _registry(tmp_path, fake_server, manager)
    try:
        tool = registry.get("lsp_definition")
        assert tool is not None and tool.read_only
        result = await registry.execute(
            "lsp_definition", json.dumps({"path": "src/main.cpp", "line": 9, "column": 14})
        )
        lines = result.splitlines()
        assert lines[0] == "定义（1 处）："
        assert lines[1] == "src/main.cpp:3:5  int add(int a, int b) {"
        # 没有 compile_commands.json：提示生成方法
        assert "cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -B build" in result

        (tmp_path / "build").mkdir()
        (tmp_path / "build" / "compile_commands.json").write_text("[]", encoding="utf-8")
        refs = await registry.execute(
            "lsp_references",
            json.dumps({"path": "src/main.cpp", "line": 9, "column": 14, "limit": 2}),
        )
        assert refs.splitlines() == [
            "引用 3 处（只显示前 2 处）：",
            "src/main.cpp:3:5  int add(int a, int b) {",
            "src/main.cpp:8:13  int x = add(1, 2);",
        ]
        assert "compile_commands" not in refs

        with pytest.raises(ToolError, match="symbol，或者同时给 line 和 column"):
            await registry.execute("lsp_definition", json.dumps({"path": "src/main.cpp"}))
        _write(tmp_path, "a.py", "x = 1\n")
        with pytest.raises(ToolError, match="未检测到 Python 语言服务器"):
            await registry.execute(
                "lsp_definition", json.dumps({"path": "a.py", "line": 1, "column": 1})
            )
        with pytest.raises(ToolError, match="越界"):
            await registry.execute(
                "lsp_definition", json.dumps({"path": "../x.cpp", "line": 1, "column": 1})
            )
    finally:
        manager.close()


@needs_cpp
async def test_lsp_tools_resolve_symbol_names(tmp_path: Path, fake_server: list[str]) -> None:
    _write(
        tmp_path,
        "widget.cpp",
        """
        namespace ui {
        class Widget {
        public:
            void draw();
        };

        void Widget::draw() {
        }
        }  // namespace ui

        void render(ui::Widget& w) {
            w.draw();
        }
        """,
    )
    manager = LspManager()
    registry = _registry(tmp_path, fake_server, manager)
    try:
        # Widget::draw 解析到类外定义那一行的 draw（而不是前面的 Widget）
        refs = await registry.execute(
            "lsp_references", json.dumps({"path": "widget.cpp", "symbol": "Widget::draw"})
        )
        assert refs.splitlines()[0] == "引用 3 处："
        assert "widget.cpp:12:7  w.draw();" in refs
        with pytest.raises(ToolError, match="没有符号"):
            await registry.execute(
                "lsp_definition", json.dumps({"path": "widget.cpp", "symbol": "nope"})
            )
    finally:
        manager.close()


async def test_lsp_tool_reports_server_failure(tmp_path: Path) -> None:
    _write(tmp_path, "main.cpp", CPP_MAIN)
    manager = LspManager()
    registry = _registry(tmp_path, [sys.executable, "-c", "pass"], manager)
    try:
        with pytest.raises(ToolError, match="clangd 查询失败"):
            await registry.execute(
                "lsp_definition", json.dumps({"path": "main.cpp", "line": 3, "column": 5})
            )
    finally:
        manager.close()


def test_registration_depends_on_clangd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = {tool.name for tool in build_default_registry(tmp_path).list_tools()}
    assert "lsp_definition" not in names  # conftest 默认 XSGENT_CLANGD=off
    monkeypatch.setenv("XSGENT_CLANGD", sys.executable)  # 任何存在的可执行文件都行：注册不启动
    names = {tool.name for tool in build_default_registry(tmp_path).list_tools()}
    assert {"lsp_definition", "lsp_references"} <= names


# ---------------- 真实 clangd ----------------

CLANGD = shutil.which("clangd")


@pytest.mark.skipif(CLANGD is None, reason="PATH 里没有 clangd")
async def test_real_clangd_cross_file_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CLANGD is not None
    monkeypatch.setenv("XSGENT_CLANGD", CLANGD)
    _write(tmp_path, "util.h", "#pragma once\nint twice(int x);\n")
    _write(tmp_path, "util.cpp", '#include "util.h"\n\nint twice(int x) {\n    return 2 * x;\n}\n')
    _write(tmp_path, "main.cpp", '#include "util.h"\n\nint main() {\n    return twice(21);\n}\n')
    commands: list[dict[str, Any]] = [
        {
            "directory": str(tmp_path),
            "file": str(tmp_path / name),
            "arguments": ["c++", "-std=c++17", "-c", name],
        }
        for name in ("util.cpp", "main.cpp")
    ]
    (tmp_path / "compile_commands.json").write_text(json.dumps(commands), encoding="utf-8")
    manager = LspManager()
    registry = ToolRegistry(tmp_path)
    assert register_lsp_tools(registry, manager=manager)
    try:
        result = await registry.execute(
            "lsp_definition", json.dumps({"path": "main.cpp", "line": 4, "column": 12})
        )
        # clangd 跳到声明或定义都算对（取决于索引是否建好）
        assert "util.h:2:5" in result or "util.cpp:3:5" in result
        assert "compile_commands" not in result
    finally:
        manager.close()


async def test_lsp_hover_and_rename(tmp_path: Path, fake_server: list[str]) -> None:
    _write(tmp_path, "src/main.cpp", CPP_MAIN)
    manager = LspManager()
    registry = _registry(tmp_path, fake_server, manager)
    position = {"path": "src/main.cpp", "line": 9, "column": 14}
    try:
        hover = await registry.execute("lsp_hover", json.dumps(position))
        assert hover.startswith("hover: add")
        preview = await registry.execute("lsp_rename", json.dumps({**position, "new_name": "sum2"}))
        assert "src/main.cpp：3 处" in preview and "预览" in preview
        assert "sum2" not in (tmp_path / "src/main.cpp").read_text(encoding="utf-8")
        applied = await registry.execute(
            "lsp_rename", json.dumps({**position, "new_name": "sum2", "apply": True})
        )
        assert "已应用" in applied
        text = (tmp_path / "src/main.cpp").read_text(encoding="utf-8")
        assert text.count("sum2") == 3 and "add(" not in text
    finally:
        manager.close()
