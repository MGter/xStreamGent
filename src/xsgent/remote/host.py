"""远端工具宿主：``python -m xsgent.remote.host --root /path``。

在远端工作区上构建与本地相同的默认工具注册表（远端自己选择沙箱后端），从 stdin 按行读请求、
并发执行、向 stdout 按行写响应。stdout 只承载协议：启动时把原 stdout 复制成协议通道，
再把文件描述符 1 指向 stderr，防止任何打印或子进程输出混进协议。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import getpass
import os
import platform
import socket
import sys
from pathlib import Path
from typing import Any

from xsgent.agent.kernel.tool_runtime import normalize_tool_status
from xsgent.agent.sandbox_linux import select_sandbox_provider
from xsgent.agent.telemetry import ToolExecMeta
from xsgent.agent.tools import (
    CURRENT_TELEMETRY,
    ToolError,
    ToolRegistry,
    build_default_registry,
)
from xsgent.remote.protocol import (
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    backend_to_json,
    decode,
    encode,
    policy_from_json,
    tool_meta_to_json,
)
from xsgent.winconsole import hidden_window_kwargs

EXEC_ALLOWED = frozenset({"git", "rg"})


class Host:
    """一个工作区的工具宿主：持有注册表（含读写状态与后台命令）直到连接结束。"""

    def __init__(self, root: Path, registry: ToolRegistry | None = None) -> None:
        self.root = root.resolve()
        if registry is None:
            provider = select_sandbox_provider()
            registry = build_default_registry(self.root, confine_to_root=True, provider=provider)
        self.registry = registry
        self.stopping = asyncio.Event()

    async def handle(self, method: str, params: dict[str, Any]) -> Any:
        if method == "hello":
            return self._hello()
        if method == "ping":
            return "pong"
        if method == "execute":
            name = str(params["name"])
            arguments = str(params.get("arguments") or "{}")
            policy = params.get("policy")
            meta = ToolExecMeta()
            token = CURRENT_TELEMETRY.set(meta)
            try:
                output = await self.registry.execute(
                    name,
                    arguments,
                    policy=policy_from_json(policy) if isinstance(policy, dict) else None,
                )
            finally:
                CURRENT_TELEMETRY.reset(token)
            normalize_tool_status(name, output, meta)
            if params.get("structured"):
                return {"output": output, "meta": tool_meta_to_json(meta)}
            return output
        if method == "context":
            return await asyncio.to_thread(self._context, bool(params.get("environment")))
        if method == "stat":
            return self._stat(str(params["path"]))
        if method == "checkpoint":
            return await asyncio.to_thread(self._checkpoint, params)
        if method == "listdir":
            return await asyncio.to_thread(self._listdir, str(params["path"]))
        if method == "browse":
            return await asyncio.to_thread(self._browse, str(params["path"]))
        if method == "read_bytes":
            return await asyncio.to_thread(
                self._read_bytes, str(params["path"]), int(params.get("limit") or 1 << 20)
            )
        if method == "exec":
            return await self._exec(params)
        if method == "shutdown":
            self.stopping.set()
            return "bye"
        raise ValueError(f"未知方法：{method}")

    def _hello(self) -> dict[str, Any]:
        provider = self.registry.provider
        sys_name = platform.system().lower()
        os_key = (
            "windows" if sys_name == "windows" else ("macos" if sys_name == "darwin" else "linux")
        )
        return {
            "protocol": PROTOCOL_VERSION,
            "root": str(self.root),
            "os": os_key,
            "sep": os.sep,
            "platform": f"{platform.system()} {platform.release()}",
            "machine": platform.machine(),
            "python": platform.python_version(),
            "hostname": socket.gethostname(),
            "user": getpass.getuser(),
            "tools": [tool.name for tool in self.registry.list_tools()],
            "backend": backend_to_json(provider.describe() if provider is not None else None),
        }

    def _context(self, with_environment: bool) -> dict[str, Any]:
        from xsgent.project_context import (
            agents_md_bootstrap_note,
            environment_note,
            project_instructions_note,
        )

        return {
            "project_note": project_instructions_note(self.root),
            "bootstrap_note": agents_md_bootstrap_note(self.root),
            "environment": environment_note(self.root) if with_environment else None,
        }

    def _inside(self, raw: str) -> Path:
        """界面类方法（列目录、预览、git）只看工作区内：越界直接拒绝。"""
        path = Path(raw)
        if not path.is_absolute():
            path = self.root / path
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"路径超出工作区：{raw}")
        return resolved

    def _stat(self, raw: str) -> list[int] | None:
        """[mtime_ns, size, 是否普通文件, 是否目录]；不存在返回 None。"""
        path = Path(raw)
        if not path.is_absolute():
            path = self.root / path
        try:
            resolved = path.resolve()
            stat = resolved.stat()
        except OSError:
            return None
        return [stat.st_mtime_ns, stat.st_size, int(resolved.is_file()), int(resolved.is_dir())]

    def _listdir(self, raw: str) -> list[list[Any]]:
        folder = self._inside(raw)
        return [
            [entry.name, entry.is_dir()] for entry in os.scandir(folder) if not entry.is_symlink()
        ]

    @staticmethod
    def _windows_drives() -> list[str]:
        if os.name != "nt":
            return []
        import string

        return [
            f"{letter}:\\" for letter in string.ascii_uppercase if os.path.isdir(f"{letter}:\\")
        ]

    def _browse(self, raw: str) -> dict[str, Any]:
        """选择工作区用：任意目录的规范路径与子目录名（只有名字，不读文件，因此不限工作区内）。"""
        drives = self._windows_drives()
        if os.name == "nt" and not raw.strip():
            return {"path": "", "dirs": [], "drives": drives}
        folder = (self.root / Path(raw).expanduser()).resolve()
        with os.scandir(folder) as entries:
            names = [entry.name for entry in entries if entry.is_dir()]
        result: dict[str, Any] = {"path": str(folder), "dirs": sorted(names, key=str.casefold)}
        if drives:
            result["drives"] = drives
        return result

    def _read_bytes(self, raw: str, limit: int) -> str:
        path = self._inside(raw)
        if not path.is_file():
            raise ValueError(f"不是普通文件：{raw}")
        with path.open("rb") as stream:
            return base64.b64encode(stream.read(max(0, limit))).decode("ascii")

    async def _exec(self, params: dict[str, Any]) -> dict[str, Any]:
        """界面用的只读辅助命令（git 状态/日志/diff、rg 文件列表）；只允许 git 与 rg。"""
        argv = [str(item) for item in params.get("argv") or []]
        if not argv or argv[0] not in EXEC_ALLOWED:
            raise ValueError(f"不允许的命令：{argv[:1]}")
        limit = int(params.get("limit") or 1 << 20)
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **hidden_window_kwargs(),
        )
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(), float(params.get("timeout") or 15)
            )
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
            raise
        return {
            "code": process.returncode,
            "stdout": base64.b64encode(stdout[:limit]).decode("ascii"),
            "truncated": len(stdout) > limit,
        }

    def _checkpoint(self, params: dict[str, Any]) -> dict[str, str] | None:
        from xsgent.agent.git_state import create_checkpoint

        checkpoint = create_checkpoint(
            self.root, str(params["session_id"]), int(params["index"]), str(params["label"])
        )
        if checkpoint is None:
            return None
        return {"ref": checkpoint.ref, "commit": checkpoint.commit}


async def serve(host: Host, reader: asyncio.StreamReader, write: Any) -> None:
    """读请求 → 并发处理 → 写响应；stdin 关闭或收到 shutdown 时结束。

    write 是接收一行 bytes 的协程函数（测试里可以换成内存实现）。
    """
    lock = asyncio.Lock()
    tasks: set[asyncio.Task[None]] = set()

    async def respond(message: dict[str, Any]) -> None:
        async with lock:
            await write(encode(message))

    async def run_one(request: dict[str, Any]) -> None:
        request_id = request.get("id")
        method = str(request.get("method", ""))
        params = request.get("params") or {}
        try:
            result = await host.handle(method, params if isinstance(params, dict) else {})
        except ToolError as exc:
            await respond({"id": request_id, "error": {"type": "ToolError", "message": str(exc)}})
        except Exception as exc:  # 远端任何异常都回给本地，宿主本身不退出
            error = {"type": type(exc).__name__, "message": str(exc)}
            await respond({"id": request_id, "error": error})
        else:
            await respond({"id": request_id, "result": result})

    stop_wait = asyncio.ensure_future(host.stopping.wait())
    try:
        while not host.stopping.is_set():
            read = asyncio.ensure_future(reader.readline())
            done, _ = await asyncio.wait({read, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            if read not in done:
                read.cancel()
                break
            line = read.result()
            if not line:
                break
            if not line.strip():
                continue
            try:
                request = decode(line)
            except ValueError as exc:
                await respond({"id": None, "error": {"type": "ProtocolError", "message": str(exc)}})
                continue
            task = asyncio.create_task(run_one(request))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.wait(tasks, timeout=5)
    finally:
        stop_wait.cancel()
        from xsgent.agent.background import JOBS

        with contextlib.suppress(Exception):
            await JOBS.close()


async def _pump_stdin_thread(reader: asyncio.StreamReader, stream: Any) -> None:
    """Windows 下 ProactorEventLoop 不支持 connect_read_pipe(sys.stdin)，改用后台线程按行转发。"""
    try:
        while True:
            line = await asyncio.to_thread(stream.readline)
            if not line:
                break
            reader.feed_data(line)
    finally:
        reader.feed_eof()


async def _main_async(root: Path) -> int:
    loop = asyncio.get_running_loop()
    protocol_fd = os.dup(1)  # 协议通道：原来的 stdout
    os.dup2(2, 1)  # 之后任何写到 fd 1 的东西都进 stderr
    sys.stdout = sys.stderr
    reader = asyncio.StreamReader(limit=MAX_LINE_BYTES)
    pump_task: asyncio.Task[None] | None = None
    if os.name == "nt":
        pump_task = asyncio.create_task(_pump_stdin_thread(reader, sys.stdin.buffer))
    else:
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out = os.fdopen(protocol_fd, "wb", buffering=0)

    async def write(data: bytes) -> None:
        await asyncio.to_thread(out.write, data)

    host = Host(root)
    try:
        await serve(host, reader, write)
    finally:
        if pump_task is not None:
            pump_task.cancel()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xsgent.remote.host")
    parser.add_argument("--root", required=True)
    args = parser.parse_args(argv)
    root = Path(os.path.expanduser(args.root))
    if not root.is_dir():
        print(f"xsgent-host: 工作区目录不存在：{root}", file=sys.stderr)
        return 3
    os.chdir(root)
    return asyncio.run(_main_async(root))


if __name__ == "__main__":
    raise SystemExit(main())
