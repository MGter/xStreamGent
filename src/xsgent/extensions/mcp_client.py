"""MCP 客户端：连接配置里的 MCP 服务器，把它们的工具接进工具注册表。

为什么用后台线程：行模式每个回合都用一次新的 ``asyncio.run``，而 MCP 连接（stdio
子进程、HTTP 会话）由 anyio 任务组持有，必须在同一个事件循环里打开和关闭。
``McpManager`` 自己开一个守护线程跑专用事件循环，每个服务器一个常驻任务持有
``Client``；调用方在任意事件循环里通过 ``run_coroutine_threadsafe`` +
``wrap_future`` 把请求转进去，所以连接可以跨回合复用，行模式与 TUI 共用一套代码。

安全边界：MCP 服务器是用户配置的外部进程或远程服务，不经过 xsgent 的沙箱。
因此非 danger 模式下每次调用 MCP 工具都要审批，除非服务器/工具在配置里标为可信
（``trust`` / ``trusted_tools``）。stdio 服务器只继承 SDK 的安全环境变量白名单，
外加配置里显式给出的 ``env`` / ``env_vars``，不会拿到 xsgent 的 API key。
"""

from __future__ import annotations

import asyncio  # 后台事件循环与跨循环调用
import atexit  # 进程退出时关闭服务器子进程
import concurrent.futures  # run_coroutine_threadsafe 返回的 Future
import contextlib  # AsyncExitStack 与 suppress
import hashlib  # 过长工具名的稳定后缀
import json  # 结构化结果转文本
import os  # 读取转发给服务器的环境变量
import re  # 工具名清洗
import threading  # 后台事件循环线程
import time  # 连接与工具调用耗时（写日志）
from collections.abc import Coroutine, Iterable  # 类型标注
from dataclasses import dataclass, field  # 状态对象
from enum import StrEnum  # 服务器状态
from pathlib import Path  # 日志与工作目录
from typing import IO, Any, TypeVar  # 类型标注

from xsgent import __version__
from xsgent.agent.tools import Tool, ToolContext, ToolError, truncate_output
from xsgent.config import McpServerConfig, xsgent_home
from xsgent.logs import get_logger, install_asyncio_handler

_log = get_logger(__name__)

T = TypeVar("T")

# 发给模型的工具名前缀与分隔符：mcp__<server>__<tool>
MCP_TOOL_PREFIX = "mcp__"
# OpenAI 兼容接口对函数名的限制：^[a-zA-Z0-9_-]{1,64}$
MAX_TOOL_NAME_LENGTH = 64
# 关闭时等待各服务器优雅退出的时间（秒）
SHUTDOWN_TIMEOUT_SECONDS = 5.0
# 旧连接退役后先等待短暂宽限，再延迟关闭（秒），避免打断刚进入的调用
RETIRED_CONNECTION_CLOSE_DELAY_SECONDS = 0.1
# 工具描述最多保留多少字符（有些服务器的描述非常长，会撑大每轮请求）
MAX_TOOL_DESCRIPTION_CHARS = 1_000
# 每段注入系统提示词的服务器使用说明最多保留多少字符
MAX_INSTRUCTIONS_CHARS = 2_000

_INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


class McpServerState(StrEnum):
    """MCP 服务器的连接状态。"""

    DISABLED = "disabled"  # 配置里 enabled = false
    PENDING = "pending"  # 还没开始连接
    CONNECTING = "connecting"  # 正在启动/握手/列工具
    READY = "ready"  # 已连接，工具可用
    FAILED = "failed"  # 连接失败或运行中断开


@dataclass(frozen=True)
class McpToolInfo:
    """MCP 服务器暴露的一个工具（已按配置过滤）。"""

    server: str  # 服务器名
    name: str  # 服务器上的原始工具名
    qualified_name: str  # 发给模型的工具名 mcp__<server>__<tool>
    description: str
    input_schema: dict[str, Any]
    trusted: bool  # 是否免逐次审批
    read_only_hint: bool | None = None  # 服务器自述的只读提示（仅展示，不作为放行依据）
    read_only: bool = False  # 由配置 read_only_tools / 可信插件显式声明的只读工具


@dataclass
class McpServerStatus:
    """给 /mcp 展示的服务器快照。"""

    name: str
    transport: str
    target: str
    state: McpServerState
    error: str | None = None
    server_info: str | None = None
    tools: list[McpToolInfo] = field(default_factory=list)
    log_path: Path | None = None
    source: str | None = None  # 贡献该服务器的插件名；None 表示用户手写
    startup_ms: int | None = None  # 最近一次连接耗时（毫秒）
    instructions_chars: int = 0
    trusted: bool = False
    generation: int = 0  # 连接代号：热重载替换时递增，旧代隔离延迟关闭


def sanitize_tool_name(server: str, tool: str) -> str:
    """拼出合法且不超长的工具名；被改写或截断时附加稳定哈希避免撞名。"""
    raw = f"{MCP_TOOL_PREFIX}{server}__{tool}"
    cleaned = _INVALID_NAME_CHARS.sub("_", raw)
    if cleaned == raw and len(cleaned) <= MAX_TOOL_NAME_LENGTH:
        return cleaned
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    head = cleaned[: MAX_TOOL_NAME_LENGTH - len(digest) - 1]
    return f"{head}_{digest}"


def _short_error(exc: BaseException) -> str:
    """把异常（含 ExceptionGroup）压成一行给用户看的说明。"""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    text = str(exc).strip() or type(exc).__name__
    return f"{type(exc).__name__}：{text}" if text != type(exc).__name__ else text


def _clip(text: str, limit: int) -> str:
    """去首尾空白并截断到 limit 字符。"""
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def format_call_result(result: Any) -> str:
    """把 CallToolResult 转成回传给模型的文本。"""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", None)
        if kind == "text":
            parts.append(str(getattr(block, "text", "")))
        elif kind in ("image", "audio"):
            mime = getattr(block, "mime_type", None) or "unknown"
            data = getattr(block, "data", "") or ""
            parts.append(f"[{kind} 内容：{mime}，约 {len(data) * 3 // 4} 字节，未展开]")
        elif kind == "resource":
            resource = getattr(block, "resource", None)
            uri = getattr(resource, "uri", "")
            text = getattr(resource, "text", None)
            if text is not None:
                parts.append(f"[资源 {uri}]\n{text}")
            else:
                mime = getattr(resource, "mime_type", None) or "unknown"
                parts.append(f"[二进制资源 {uri}（{mime}），未展开]")
        elif kind == "resource_link":
            uri = getattr(block, "uri", "")
            name = getattr(block, "name", "")
            parts.append(f"[资源链接 {name} {uri}]".replace("  ", " "))
        else:
            parts.append(f"[不支持的内容类型 {kind}]")
    structured = getattr(result, "structured_content", None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False, indent=2))
    text = "\n".join(part for part in parts if part)
    return text or "（工具没有返回内容）"


def _resolve_env(config: McpServerConfig) -> dict[str, str]:
    """stdio 服务器的额外环境变量：配置的明文值 + 从当前环境转发的变量。"""
    env = dict(config.env)
    for name in config.env_vars:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


def _resolve_headers(config: McpServerConfig) -> dict[str, str]:
    """HTTP 服务器的请求头；Bearer token 在连接时才从环境变量读取。"""
    headers = dict(config.headers)
    if config.bearer_token is not None:
        headers["Authorization"] = f"Bearer {config.bearer_token.get_secret_value()}"
    elif config.bearer_token_env_var is not None:
        token = os.environ.get(config.bearer_token_env_var, "").strip()
        if not token:
            raise ToolError(
                f"环境变量 {config.bearer_token_env_var} 未设置，无法连接 MCP 服务器 {config.name}"
            )
        headers["Authorization"] = f"Bearer {token}"
    return headers


class _Connection:
    """一个服务器的运行时状态；字段只在管理器的事件循环线程里修改。"""

    def __init__(self, config: McpServerConfig, log_path: Path, *, generation: int = 0) -> None:
        self.config = config
        self.log_path = log_path
        self.generation = generation
        self.state = McpServerState.DISABLED if not config.enabled else McpServerState.PENDING
        self.error: str | None = None
        self.server_info: str | None = None
        self.tools: list[McpToolInfo] = []
        self.client: Any = None
        self.task: asyncio.Task[None] | None = None
        self.ready: asyncio.Event | None = None
        self.stop: asyncio.Event | None = None
        self.reported = False  # 失败是否已经向用户报告过
        self.server_instructions: str | None = None  # 服务器握手时返回的使用说明
        self.startup_ms: int | None = None
        self.retired = False  # 已被新快照替换/删除，等待延迟关闭
        self.in_flight = 0  # 正在进行中的工具调用数
        self.in_flight_zero: asyncio.Event | None = None

    def snapshot(self) -> McpServerStatus:
        inst_chars = len(self.config.instructions or "") + len(self.server_instructions or "")
        return McpServerStatus(
            name=self.config.name,
            transport=self.config.transport,
            target=self.config.describe_target(),
            state=self.state,
            error=self.error,
            server_info=self.server_info,
            tools=list(self.tools),
            log_path=self.log_path if self.config.transport == "stdio" else None,
            source=self.config.source,
            startup_ms=self.startup_ms,
            instructions_chars=inst_chars,
            trusted=self.config.trust,
            generation=self.generation,
        )


# 单个 MCP 工具结果进入上下文的字符预算（超限走脱敏 + 留底 + head-tail）
MCP_OUTPUT_BUDGET_CHARS = 8_000


def _compact_mcp_output(text: str, context: ToolContext) -> str:
    """对 MCP 工具返回值做脱敏、预算控制和原文留底，避免超大检索结果塞爆上下文。"""
    from xsgent.agent.result_tools import spill_output

    return spill_output(text, context, budget=MCP_OUTPUT_BUDGET_CHARS)


class McpManager:
    """管理所有 MCP 服务器连接；线程安全，可在任意事件循环里使用。"""

    def __init__(
        self,
        configs: Iterable[McpServerConfig],
        *,
        root: Path,
        log_dir: Path | None = None,
    ) -> None:
        self._root = root.resolve()
        self._log_dir = log_dir if log_dir is not None else xsgent_home() / "logs" / "mcp"
        self._generation = 0
        self._retired: list[_Connection] = []
        self._retire_tasks: set[asyncio.Task[None]] = set()
        self._connections = {config.name: self._make_connection(config) for config in configs}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._atexit_registered = False

    def _make_connection(self, config: McpServerConfig) -> _Connection:
        """创建新一代连接对象（代号单调递增）。"""
        self._generation += 1
        return _Connection(
            config,
            self._log_dir / f"{config.name}.log",
            generation=self._generation,
        )

    # ---- 基本信息 ---------------------------------------------------------

    @property
    def configured(self) -> bool:
        """是否配置了任何服务器（包括被禁用的）。"""
        return bool(self._connections)

    def statuses(self) -> list[McpServerStatus]:
        """所有服务器的状态快照（按名字排序）。"""
        return [self._connections[name].snapshot() for name in sorted(self._connections)]

    # ---- 后台事件循环 -----------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """按需启动后台线程与事件循环。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("MCP 管理器已关闭")
            if self._loop is None:
                loop = asyncio.new_event_loop()
                # 后台循环里没人接住的异常（如连接任务崩溃）记进日志，不打到终端
                install_asyncio_handler(loop, echo=False)
                thread = threading.Thread(target=loop.run_forever, name="xsgent-mcp", daemon=True)
                thread.start()
                self._loop = loop
                self._thread = thread
                if not self._atexit_registered:
                    atexit.register(self.close)
                    self._atexit_registered = True
            return self._loop

    def _submit(self, coro: Coroutine[Any, Any, T]) -> concurrent.futures.Future[T]:
        """把协程交给后台事件循环执行。"""
        try:
            loop = self._ensure_loop()
        except BaseException:
            coro.close()  # 没机会执行的协程要显式关闭，避免 “never awaited” 警告
            raise
        return asyncio.run_coroutine_threadsafe(coro, loop)

    async def _run(self, coro: Coroutine[Any, Any, T]) -> T:
        """在调用方的事件循环里等待后台协程；调用方被取消时一并取消后台任务。"""
        return await asyncio.wrap_future(self._submit(coro))

    # ---- 连接 -------------------------------------------------------------

    def warm_up(self) -> None:
        """在后台开始连接所有已启用服务器，不等待结果（启动时调用，减少首轮等待）。"""
        if not any(c.state is McpServerState.PENDING for c in self._connections.values()):
            return
        self._submit(self._begin_many(list(self._connections)))

    async def wait_ready(self, timeout: float = 0.3) -> list[McpServerStatus]:
        """最多等待 ``timeout`` 秒返回已就绪服务器子集，不取消后台握手任务。"""
        if not any(c.config.enabled for c in self._connections.values()):
            return []
        future = self._submit(self._wait_ready_on_loop(max(0.0, timeout)))
        return await asyncio.wrap_future(future)

    def pending_failures(self) -> list[McpServerStatus]:
        """取出尚未报告过的失败状态（每次失败只报告一次）。"""
        failures: list[McpServerStatus] = []
        for name in sorted(self._connections):
            conn = self._connections[name]
            if conn.state is McpServerState.FAILED and not conn.reported:
                conn.reported = True
                failures.append(conn.snapshot())
        return failures

    def connecting_names(self) -> list[str]:
        """仍处于 CONNECTING 的已启用服务器名。"""
        return [
            name
            for name in sorted(self._connections)
            if self._connections[name].config.enabled
            and self._connections[name].state is McpServerState.CONNECTING
        ]

    async def start(self) -> list[McpServerStatus]:
        """确保所有已启用服务器都已连接或失败；返回尚未报告过的失败状态。

        正在连接（包括 ``warm_up`` 发起的）的服务器会等它结束；已就绪或已失败的不会
        重连，要重连用 ``restart``。每次失败只报告一次。
        """
        if not any(c.config.enabled for c in self._connections.values()):
            return []
        await self._run(self._start_many(list(self._connections)))
        return self.pending_failures()

    async def restart(self, name: str | None = None) -> list[McpServerStatus]:
        """断开并重新连接指定服务器（None 表示全部已启用服务器），返回它们的状态。"""
        names = (
            [name]
            if name is not None
            else [n for n, c in self._connections.items() if c.config.enabled]
        )
        for item in names:
            conn = self._connections.get(item)
            if conn is None:
                raise KeyError(item)
            if not conn.config.enabled:
                raise ValueError(f"MCP 服务器 {item} 已在配置中禁用")
        await self._run(self._restart_many(names))
        return [self._connections[item].snapshot() for item in names]

    async def _restart_many(self, names: list[str]) -> None:
        for name in names:
            await self._stop_one(self._connections[name])
            self._connections[name].state = McpServerState.PENDING
        await self._start_many(names)

    async def _begin_many(self, names: list[str]) -> None:
        """（后台循环）启动待连接服务器并立即返回，不等待握手完成。"""
        self._launch_on_loop(names)

    def _launch_on_loop(
        self, names: list[str], *, wait_ready: bool = False
    ) -> list[Coroutine[Any, Any, Any]]:
        """（后台循环）为 PENDING 服务器创建常驻任务。

        ``wait_ready=False`` 时只启动后台任务，不构造 ready.wait() 协程，避免
        丢弃未 await 的协程对象（资源告警）。
        """
        waits: list[Coroutine[Any, Any, Any]] = []
        for name in names:
            conn = self._connections.get(name)
            if conn is None:
                continue
            if conn.state is McpServerState.PENDING:
                conn.state = McpServerState.CONNECTING
                conn.error = None
                conn.reported = False
                conn.ready = asyncio.Event()
                conn.stop = asyncio.Event()
                if conn.in_flight_zero is None:
                    conn.in_flight_zero = asyncio.Event()
                    conn.in_flight_zero.set()
                conn.task = asyncio.create_task(
                    self._serve(conn), name=f"mcp:{name}:{conn.generation}"
                )
            if wait_ready and conn.state is McpServerState.CONNECTING and conn.ready is not None:
                waits.append(conn.ready.wait())
        return waits

    async def _wait_ready_on_loop(self, timeout: float) -> list[McpServerStatus]:
        """（后台循环）等待最多 timeout 秒，返回当前已就绪状态。"""
        waits = self._launch_on_loop(list(self._connections), wait_ready=True)
        tasks = [asyncio.create_task(wait) for wait in waits]
        if tasks:
            try:
                _, pending = await asyncio.wait(tasks, timeout=timeout)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
        return [
            self._connections[name].snapshot()
            for name in sorted(self._connections)
            if self._connections[name].state is McpServerState.READY
        ]

    async def _start_many(self, names: list[str]) -> None:
        """（后台循环）并发启动待连接的服务器，并等待所有连接中的服务器就绪或失败。"""
        waits = self._launch_on_loop(names, wait_ready=True)
        if waits:
            await asyncio.gather(*waits)

    async def _serve(self, conn: _Connection) -> None:
        """（后台循环）一个服务器的整个生命周期：连接 → 等待停止 → 断开。

        任何异常（包括缺少 mcp 包的 ImportError）都必须落到 finally 里 set ready：
        否则 _start_many 的 gather 永远等不到，每个回合都会卡在 prepare_turn。
        """
        assert conn.ready is not None and conn.stop is not None
        config = conn.config
        started = time.monotonic()
        _log.info("MCP %s 开始连接：%s", config.name, config.describe_target())
        try:
            # 惰性导入：没配 MCP 时不付出导入成本；放在 try 里，导入失败也按连接失败处理
            from mcp import Client
            from mcp.types import Implementation

            async with contextlib.AsyncExitStack() as stack:
                async with asyncio.timeout(config.startup_timeout_seconds):
                    transport = await self._open_transport(conn, stack)
                    client = await stack.enter_async_context(
                        Client(
                            transport,
                            client_info=Implementation(name="xsgent", version=__version__),
                        )
                    )
                    tools = await self._list_tools(client, config)
                info = client.server_info
                conn.server_info = (
                    f"{info.name} {info.version}".strip() if info is not None else None
                )
                conn.server_instructions = (client.instructions or "").strip() or None
                conn.client = client
                conn.tools = tools
                conn.startup_ms = max(0, round((time.monotonic() - started) * 1000))
                conn.state = McpServerState.READY
                conn.ready.set()
                _log.info(
                    "MCP %s 已就绪 耗时%.2fs 工具%d个 服务器=%s",
                    config.name,
                    time.monotonic() - started,
                    len(tools),
                    conn.server_info or "?",
                )
                await conn.stop.wait()
        except TimeoutError:
            conn.state = McpServerState.FAILED
            conn.error = f"连接超时（{config.startup_timeout_seconds:g} 秒）"
        except ImportError as exc:
            conn.state = McpServerState.FAILED
            conn.error = (
                f"缺少依赖 {exc.name or 'mcp'}：当前 Python 环境没装 MCP SDK，"
                "用 uv tool 安装的请执行 uv tool install --reinstall <xsgent 源码目录>"
            )
        except asyncio.CancelledError:
            if conn.state is not McpServerState.READY:
                conn.state = McpServerState.FAILED
                conn.error = conn.error or "连接被取消"
            raise
        except BaseException as exc:  # ExceptionGroup 也要接住，不能让线程崩掉
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            conn.state = McpServerState.FAILED
            conn.error = _short_error(exc)
        else:
            # 正常停止（stop 事件）：保持 READY 以外的状态由调用方决定
            if conn.state is McpServerState.READY:
                conn.state = McpServerState.PENDING
        finally:
            conn.client = None
            if conn.state is not McpServerState.READY:
                conn.tools = []
            if conn.state is McpServerState.FAILED:
                _log.warning(
                    "MCP %s 连接失败 耗时%.2fs：%s（服务器日志：%s）",
                    config.name,
                    time.monotonic() - started,
                    conn.error,
                    conn.log_path,
                )
            else:
                _log.info("MCP %s 已断开", config.name)
            conn.ready.set()

    async def _open_transport(self, conn: _Connection, stack: contextlib.AsyncExitStack) -> Any:
        """（后台循环）按配置构造 stdio 或 Streamable HTTP 传输。"""
        config = conn.config
        if config.url is not None:
            import httpx2  # mcp SDK 的 HTTP 依赖
            from mcp.client.streamable_http import streamable_http_client

            http_client = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=_resolve_headers(config),
                    timeout=httpx2.Timeout(30.0, read=300.0),
                )
            )
            return streamable_http_client(config.url, http_client=http_client)

        from mcp.client.stdio import StdioServerParameters, stdio_client

        assert config.command is not None
        cwd = Path(config.cwd).expanduser() if config.cwd is not None else self._root
        if not cwd.is_absolute():
            cwd = self._root / cwd
        conn.log_path.parent.mkdir(parents=True, exist_ok=True)
        # 服务器的 stderr 写进日志文件，不能打到终端上搅乱行模式或 TUI
        errlog: IO[str] = stack.enter_context(
            conn.log_path.open("a", encoding="utf-8", errors="replace")
        )
        params = StdioServerParameters(
            command=config.command,
            args=list(config.args),
            env=_resolve_env(config) or None,
            cwd=cwd,
        )
        return stdio_client(params, errlog=errlog)

    @staticmethod
    async def _list_tools(client: Any, config: McpServerConfig) -> list[McpToolInfo]:
        """（后台循环）分页列出工具并按配置过滤。"""
        tools: list[McpToolInfo] = []
        seen: set[str] = set()
        cursor: str | None = None
        for _ in range(100):  # 防御异常服务器无限翻页
            page = await client.list_tools(cursor=cursor)
            for tool in page.tools:
                if config.enabled_tools is not None and tool.name not in config.enabled_tools:
                    continue
                if tool.name in config.disabled_tools:
                    continue
                qualified = sanitize_tool_name(config.name, tool.name)
                if qualified in seen:
                    continue
                seen.add(qualified)
                schema = dict(tool.input_schema or {})
                schema.setdefault("type", "object")
                if schema.get("type") == "object":
                    schema.setdefault("properties", {})
                annotations = getattr(tool, "annotations", None)
                description = (tool.description or "").strip()
                if len(description) > MAX_TOOL_DESCRIPTION_CHARS:
                    description = description[:MAX_TOOL_DESCRIPTION_CHARS] + "…"
                note = dict(config.tool_notes).get(tool.name)
                if note:  # 插件补充的说明在截断之后追加，保证不被截掉
                    description = f"{description}\n{note}" if description else note
                tools.append(
                    McpToolInfo(
                        server=config.name,
                        name=tool.name,
                        qualified_name=qualified,
                        description=description,
                        input_schema=schema,
                        trusted=config.trust or tool.name in config.trusted_tools,
                        read_only_hint=getattr(annotations, "read_only_hint", None),
                        read_only=tool.name in config.read_only_tools,
                    )
                )
            cursor = page.next_cursor
            if cursor is None:
                break
        return tools

    # ---- 工具调用 ---------------------------------------------------------

    async def call_tool(
        self, server: str, tool: str, arguments: dict[str, Any], *, truncate: bool = True
    ) -> str:
        """调用某个服务器上的工具，返回文本结果；失败抛 ToolError。"""
        conn = self._connections.get(server)
        if conn is None:
            raise ToolError(f"未知 MCP 服务器：{server}")
        return await self._run(self._call(conn, tool, arguments, truncate=truncate))

    async def _call(
        self, conn: _Connection, tool: str, arguments: dict[str, Any], *, truncate: bool = True
    ) -> str:
        """（后台循环）真正发起 tools/call。"""
        client = conn.client
        if client is None or conn.state is not McpServerState.READY:
            detail = f"：{conn.error}" if conn.error else ""
            raise ToolError(
                f"MCP 服务器 {conn.config.name} 未连接（{conn.state.value}{detail}），"
                "可以让用户用 /mcp restart 重连。"
            )
        timeout = conn.config.tool_timeout_seconds
        started = time.monotonic()
        name = conn.config.name
        conn.in_flight += 1
        if conn.in_flight_zero is not None:
            conn.in_flight_zero.clear()
        try:
            async with asyncio.timeout(timeout):
                result = await client.call_tool(tool, arguments)
        except TimeoutError as exc:
            _log.warning("MCP %s/%s 超时（%gs）", name, tool, timeout)
            raise ToolError(f"MCP 工具 {tool} 执行超时（{timeout:g} 秒）") from exc
        except Exception as exc:
            _log.warning("MCP %s/%s 调用失败：%s", name, tool, _short_error(exc))
            raise ToolError(f"MCP 工具 {tool} 调用失败：{_short_error(exc)}") from exc
        finally:
            conn.in_flight -= 1
            if conn.in_flight == 0 and conn.in_flight_zero is not None:
                conn.in_flight_zero.set()
        _log.info("MCP %s/%s 完成 耗时%.2fs", name, tool, time.monotonic() - started)
        raw_text = format_call_result(result)
        if getattr(result, "is_error", False):
            raise ToolError(f"MCP 工具 {tool} 返回错误：{truncate_output(raw_text)}")
        return truncate_output(raw_text) if truncate else raw_text

    # ---- 注册表集成 -------------------------------------------------------

    def registry_tools(self) -> list[Tool]:
        """把所有就绪服务器的工具包装成注册表里的 Tool。"""
        result: list[Tool] = []
        for name in sorted(self._connections):
            conn = self._connections[name]
            if conn.state is not McpServerState.READY:
                continue
            for info in conn.tools:
                result.append(self._wrap(info))
        return result

    def prompt_notes_by_server(self) -> dict[str, str]:
        """按服务器名返回已就绪服务器的使用说明（配置/插件给的 + 服务器自报的）。

        没连上或没有暴露工具的服务器不注入，避免模型去调用不存在的工具。
        """
        notes: dict[str, str] = {}
        for name in sorted(self._connections):
            conn = self._connections[name]
            if conn.state is not McpServerState.READY or not conn.tools:
                continue
            parts = [
                _clip(text, MAX_INSTRUCTIONS_CHARS)
                for text in (conn.config.instructions, conn.server_instructions)
                if text and text.strip()
            ]
            if parts:
                prefix = sanitize_tool_name(name, "")
                notes[name] = f"MCP server `{name}` (tools named `{prefix}*`):\n" + "\n".join(parts)
        return notes

    def prompt_notes(self) -> list[str]:
        """已就绪服务器的使用说明列表，用于系统提示词。"""
        return list(self.prompt_notes_by_server().values())

    def catalog_for_telemetry(self) -> tuple[dict[str, object], ...]:
        """导出已配置 MCP 服务器的暴露元信息（供 context/snapshot 遥测使用）。"""
        from xsgent.agent.context import estimate_tokens

        items: list[dict[str, object]] = []
        for name in sorted(self._connections):
            conn = self._connections[name]
            schema_text = (
                json.dumps(
                    [
                        {
                            "name": t.qualified_name,
                            "description": t.description,
                            "parameters": t.input_schema,
                        }
                        for t in conn.tools
                    ],
                    ensure_ascii=False,
                )
                if conn.tools
                else ""
            )
            inst_text = "\n".join(
                t for t in (conn.config.instructions, conn.server_instructions) if t and t.strip()
            )
            items.append(
                {
                    "name": name,
                    "state": conn.state.value,
                    "tool_count": len(conn.tools),
                    "schema_tokens": estimate_tokens(schema_text) if schema_text else 0,
                    "instructions_tokens": estimate_tokens(inst_text) if inst_text else 0,
                    "startup_ms": conn.startup_ms,
                    "trusted": conn.config.trust,
                }
            )
        return tuple(items)

    def _wrap(self, info: McpToolInfo) -> Tool:
        manager = self

        async def handler(args: dict[str, Any], context: ToolContext) -> str:
            from xsgent.agent.telemetry import ReasonCode, ToolStatus

            try:
                raw = await manager.call_tool(info.server, info.name, args, truncate=False)
                return _compact_mcp_output(raw, context)
            except ToolError as exc:
                meta = context.telemetry
                if meta is not None:
                    text = str(exc)
                    if "超时" in text:
                        meta.status = ToolStatus.TIMEOUT
                        meta.reason_code = ReasonCode.MCP_TIMEOUT
                    elif "未连接" in text:
                        meta.status = ToolStatus.FAILED
                        meta.reason_code = ReasonCode.MCP_DISCONNECTED
                    else:
                        meta.status = ToolStatus.FAILED
                        meta.reason_code = ReasonCode.MCP_TOOL_ERROR
                raise

        prefix = f"[MCP 服务器 {info.server} 的工具 {info.name}，在 xsgent 沙箱之外执行]"
        description = f"{prefix} {info.description}" if info.description else prefix
        return Tool(
            name=info.qualified_name,
            description=description,
            args_model=None,
            handler=handler,
            parameters=info.input_schema,
            source=f"mcp:{info.server}",
            requires_approval=not info.trusted,
            approval_reason=(f"MCP 服务器 {info.server} 的工具 {info.name} 在 xsgent 沙箱之外执行"),
            read_only=info.read_only,
        )

    # ---- 热重载增量协调 ---------------------------------------------------

    def reconcile(
        self,
        configs: Iterable[McpServerConfig],
        *,
        close_delay: float | None = None,
    ) -> list[McpServerStatus]:
        """按新配置增量协调连接：保留未变更连接，后台启动新增/变更，旧代延迟关闭。"""
        if self._closed:
            raise RuntimeError("MCP 管理器已关闭")
        ordered: dict[str, McpServerConfig] = {}
        for config in configs:
            ordered[config.name] = config
        delay = (
            RETIRED_CONNECTION_CLOSE_DELAY_SECONDS if close_delay is None else max(0.0, close_delay)
        )
        future = self._submit(self._reconcile_on_loop(ordered, delay))
        future.result(timeout=SHUTDOWN_TIMEOUT_SECONDS * 2)
        return self.statuses()

    async def _reconcile_on_loop(self, configs: dict[str, McpServerConfig], delay: float) -> None:
        """（后台循环）在专用循环里替换连接表并安排旧连接退役。"""
        to_retire: list[_Connection] = []
        for name in list(self._connections):
            old = self._connections[name]
            new = configs.get(name)
            if new is None or old.config != new:
                del self._connections[name]
                old.retired = True
                self._retired.append(old)
                to_retire.append(old)
        for name in sorted(configs):
            if name not in self._connections:
                self._connections[name] = self._make_connection(configs[name])
        for old in to_retire:
            task = asyncio.create_task(
                self._retire_connection(old, delay),
                name=f"mcp-retire:{old.config.name}:{old.generation}",
            )
            self._retire_tasks.add(task)
            task.add_done_callback(self._retire_tasks.discard)
        self._launch_on_loop(list(self._connections))

    async def _retire_connection(self, conn: _Connection, delay: float) -> None:
        """（后台循环）旧代号连接延迟关闭：避开宽限与进行中的调用后再停。"""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if conn.in_flight > 0 and conn.in_flight_zero is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        conn.in_flight_zero.wait(), timeout=SHUTDOWN_TIMEOUT_SECONDS
                    )
            await self._stop_one(conn)
        finally:
            if conn in self._retired:
                self._retired.remove(conn)

    # ---- 关闭 -------------------------------------------------------------

    async def _stop_one(self, conn: _Connection) -> None:
        """（后台循环）通知一个服务器停止并等待它退出。"""
        task = conn.task
        if task is None:
            return
        if conn.stop is not None:
            conn.stop.set()
        done, _ = await asyncio.wait({task}, timeout=SHUTDOWN_TIMEOUT_SECONDS)
        if not done:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        conn.task = None

    async def _shutdown(self) -> None:
        """（后台循环）并发停止所有活跃与已退役连接。"""
        for task in list(self._retire_tasks):
            task.cancel()
        if self._retire_tasks:
            await asyncio.gather(*self._retire_tasks, return_exceptions=True)
        self._retire_tasks.clear()
        connections = [*self._connections.values(), *self._retired]
        await asyncio.gather(
            *(self._stop_one(conn) for conn in connections),
            return_exceptions=True,
        )
        self._retired.clear()

    def close(self) -> None:
        """关闭所有连接并停止后台线程；可重复调用，不能在后台线程里调用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            future.result(timeout=SHUTDOWN_TIMEOUT_SECONDS * 2)
        except Exception:
            pass  # 尽力而为：退出路径上不能因为关闭失败再抛错
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=SHUTDOWN_TIMEOUT_SECONDS)
            if not thread.is_alive():
                loop.close()

    async def aclose(self) -> None:
        """在事件循环里关闭（不阻塞调用方的循环）。"""
        await asyncio.to_thread(self.close)
