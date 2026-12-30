"""最小的异步 LSP 客户端：通过子进程的 stdin/stdout 与语言服务器通信。

只实现导航需要的部分：initialize / initialized、textDocument/didOpen / didChange、
textDocument/definition、textDocument/references、workspace/symbol、shutdown / exit。
服务器发来的请求（workspace/configuration、window/workDoneProgress/create 等）一律回一个
空结果，通知直接忽略。一个客户端绑定在创建它的事件循环上（由 :mod:`manager` 统一放在后台线程）。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from xsgent.agent.lsp.protocol import (
    ProtocolError,
    encode_message,
    path_to_uri,
    read_message,
    uri_to_path,
)
from xsgent.agent.process_environment import build_target_env
from xsgent.winconsole import hidden_window_kwargs

REQUEST_TIMEOUT = 60.0  # 首次请求要等服务器解析文件（大型 C++ 翻译单元可能较慢）
SHUTDOWN_TIMEOUT = 5.0


class LspError(Exception):
    """语言服务器启动失败、已退出、返回错误或超时。"""


@dataclass(frozen=True)
class Location:
    """一个源码位置：0 起的行号与 UTF-16 列号（LSP 原样）。"""

    path: Path
    line: int
    character: int


def _locations(result: Any) -> list[Location]:
    """definition / references 的结果（Location / Location[] / LocationLink[] / null）转成列表。"""
    if result is None:
        return []
    items = result if isinstance(result, list) else [result]
    found: list[Location] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri")
        span = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
        if not isinstance(uri, str) or not isinstance(span, dict):
            continue
        start = span.get("start") or {}
        found.append(
            Location(uri_to_path(uri), int(start.get("line", 0)), int(start.get("character", 0)))
        )
    return found


class LspClient:
    """一个语言服务器进程的连接。"""

    def __init__(
        self,
        command: Sequence[str],
        root: Path,
        *,
        request_timeout: float = REQUEST_TIMEOUT,
        log_path: Path | None = None,
    ) -> None:
        self.command = list(command)
        self.root = root.resolve()
        self.request_timeout = request_timeout
        self.log_path = log_path
        self.server_capabilities: dict[str, Any] = {}
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._opened: dict[Path, tuple[int, str]] = {}  # 已打开文档 → (版本号, 内容)
        self._log: IO[bytes] | None = None
        self._exit_reason: str | None = None

    # ---- 生命周期 ---------------------------------------------------------

    @property
    def alive(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and self._exit_reason is None
        )

    async def start(self) -> None:
        """启动服务器进程并完成 initialize 握手。"""
        stderr: Any = asyncio.subprocess.DEVNULL
        if self.log_path is not None:

            def _open_log() -> Any:
                assert self.log_path is not None
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                return self.log_path.open("ab")

            with contextlib.suppress(OSError):
                self._log = await asyncio.to_thread(_open_log)
                stderr = self._log
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                cwd=self.root,
                env=build_target_env(profile="lsp").env,
                **hidden_window_kwargs(),
            )
        except OSError as exc:
            self._close_log()
            raise LspError(f"无法启动语言服务器 {self.command[0]}：{exc}") from exc
        self._reader = asyncio.create_task(self._read_loop(), name="xsgent-lsp-reader")
        result = await self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "clientInfo": {"name": "xsgent"},
                "rootUri": path_to_uri(self.root),
                "workspaceFolders": [{"uri": path_to_uri(self.root), "name": self.root.name}],
                "capabilities": {
                    "general": {"positionEncodings": ["utf-16"]},
                    "textDocument": {
                        "definition": {"linkSupport": True},
                        "references": {},
                        "synchronization": {"didSave": False},
                    },
                    "workspace": {"symbol": {}, "workspaceFolders": True},
                },
            },
        )
        if isinstance(result, dict):
            self.server_capabilities = result.get("capabilities") or {}
        await self.notify("initialized", {})

    async def shutdown(self) -> None:
        """礼貌关闭：shutdown 请求 + exit 通知；超时或失败就直接结束进程。"""
        process = self._process
        if process is None:
            return
        try:
            if self.alive:
                await self.request("shutdown", None, timeout=SHUTDOWN_TIMEOUT)
                await self.notify("exit", None)
                await asyncio.wait_for(process.wait(), SHUTDOWN_TIMEOUT)
        except (LspError, TimeoutError, OSError):
            pass
        finally:
            self.kill()
            if self._reader is not None:
                self._reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._reader
            self._close_log()

    def kill(self) -> None:
        """立即结束服务器进程（同步，可在退出时调用）。"""
        process = self._process
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
        self._fail_pending("语言服务器已关闭")
        self._close_log()  # 子进程持有自己的文件描述符，这里关掉不影响它

    def _close_log(self) -> None:
        if self._log is not None:
            with contextlib.suppress(OSError):
                self._log.close()
            self._log = None

    # ---- 收发 -------------------------------------------------------------

    async def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or not self.alive:
            raise LspError(self._exit_reason or "语言服务器没有运行")
        data = encode_message({"jsonrpc": "2.0", **message})
        async with self._write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (ConnectionError, OSError) as exc:
                raise LspError(f"向语言服务器写入失败：{exc}") from exc

    async def request(self, method: str, params: Any, *, timeout: float | None = None) -> Any:
        """发请求并等待结果；服务器返回 error 时抛 LspError。"""
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout or self.request_timeout)
        except (asyncio.CancelledError, TimeoutError) as exc:
            # Standard LSP cancellation notification. The peer may ignore it;
            # local cancellation is not a guarantee of server-side completion.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.notify("$/cancelRequest", {"id": request_id}), 0.5)
            if isinstance(exc, TimeoutError):
                raise LspError(f"语言服务器响应超时（{method}）") from exc
            raise
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: Any) -> None:
        await self._send({"method": method, "params": params})

    async def _read_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        reason = "语言服务器已退出"
        try:
            while True:
                message = await read_message(process.stdout)
                if message is None:
                    break
                await self._dispatch(message)
        except ProtocolError as exc:
            reason = f"语言服务器输出无法解析：{exc}"
        except (ConnectionError, OSError) as exc:
            reason = f"读取语言服务器输出失败：{exc}"
        finally:
            code = process.returncode
            self._exit_reason = reason + (f"（退出码 {code}）" if code is not None else "")
            self._fail_pending(self._exit_reason)

    async def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        message_id = message.get("id")
        if method is None:  # 响应
            future = self._pending.get(message_id) if isinstance(message_id, int) else None
            if future is None or future.done():
                return
            error = message.get("error")
            if error is not None:
                text = error.get("message", error) if isinstance(error, dict) else error
                future.set_exception(LspError(f"语言服务器返回错误：{text}"))
            else:
                future.set_result(message.get("result"))
            return
        if message_id is None:
            return  # 通知（日志、诊断、进度）：不需要
        # 服务器发来的请求：给一个“无内容”的成功响应，免得它一直等
        result: Any = None
        if method == "workspace/configuration":
            params = message.get("params") or {}
            items = params.get("items") if isinstance(params, dict) else None
            result = [None] * (len(items) if isinstance(items, list) else 0)
        with contextlib.suppress(LspError):
            await self._send({"id": message_id, "result": result})

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(LspError(reason))

    # ---- 文档与导航 -------------------------------------------------------

    async def sync_document(self, path: Path, language_id: str) -> None:
        """确保服务器看到文件的当前内容：首次 didOpen，内容变了 didChange（全量）。"""
        path = await asyncio.to_thread(path.resolve)
        try:
            text = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
        except OSError as exc:
            raise LspError(f"无法读取文件：{exc}") from exc
        uri = path_to_uri(path)
        opened = self._opened.get(path)
        if opened is None:
            await self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": language_id,
                        "version": 1,
                        "text": text,
                    }
                },
            )
            self._opened[path] = (1, text)
        elif opened[1] != text:
            version = opened[0] + 1
            await self.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": version},
                    "contentChanges": [{"text": text}],
                },
            )
            self._opened[path] = (version, text)

    def _position(self, path: Path, line: int, character: int) -> dict[str, Any]:
        return {
            "textDocument": {"uri": path_to_uri(path)},
            "position": {"line": line, "character": character},
        }

    async def definition(self, path: Path, line: int, character: int) -> list[Location]:
        result = await self.request(
            "textDocument/definition", self._position(path, line, character)
        )
        return _locations(result)

    async def references(
        self, path: Path, line: int, character: int, *, include_declaration: bool = True
    ) -> list[Location]:
        params = self._position(path, line, character)
        params["context"] = {"includeDeclaration": include_declaration}
        return _locations(await self.request("textDocument/references", params))

    async def hover(self, path: Path, line: int, character: int) -> str:
        """悬停信息：类型、文档，宏会给出展开结果（clangd）。"""
        result = await self.request("textDocument/hover", self._position(path, line, character))
        if not isinstance(result, dict):
            return ""
        contents = result.get("contents")
        if isinstance(contents, dict):
            return str(contents.get("value", ""))
        if isinstance(contents, list):
            return "\n".join(
                str(item.get("value", "")) if isinstance(item, dict) else str(item)
                for item in contents
            )
        return str(contents or "")

    async def rename(
        self, path: Path, line: int, character: int, new_name: str
    ) -> dict[Path, list[tuple[int, int, int, int, str]]]:
        """语义改名：返回 {文件: [(起行, 起列, 止行, 止列, 新文本)]}（UTF-16 列）。"""
        params = self._position(path, line, character)
        params["newName"] = new_name
        result = await self.request("textDocument/rename", params)
        edits: dict[Path, list[tuple[int, int, int, int, str]]] = {}

        def add(uri: str, items: Any) -> None:
            for item in items or []:
                rng = item.get("range", {}) if isinstance(item, dict) else {}
                start, end = rng.get("start", {}), rng.get("end", {})
                edits.setdefault(uri_to_path(uri), []).append(
                    (
                        int(start.get("line", 0)),
                        int(start.get("character", 0)),
                        int(end.get("line", 0)),
                        int(end.get("character", 0)),
                        str(item.get("newText", "")),
                    )
                )

        if isinstance(result, dict):
            for uri, items in (result.get("changes") or {}).items():
                add(uri, items)
            for change in result.get("documentChanges") or []:
                if isinstance(change, dict) and "textDocument" in change:
                    add(change["textDocument"].get("uri", ""), change.get("edits"))
        return edits

    async def workspace_symbol(self, query: str) -> list[tuple[str, Location]]:
        result = await self.request("workspace/symbol", {"query": query})
        found: list[tuple[str, Location]] = []
        for item in result or []:
            if not isinstance(item, dict):
                continue
            locations = _locations(item.get("location"))
            if locations:
                container = item.get("containerName") or ""
                name = f"{container}::{item.get('name', '')}" if container else item.get("name", "")
                found.append((str(name), locations[0]))
        return found
