"""HTTP 传输：创建客户端、带重试地发请求、提取错误信息、解码 SSE。

httpx2 的导入放在函数里：导入它要几十毫秒，而大多数启动并不会马上发请求。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from xsgent.protocols._base import Endpoint, ProtocolError, ProtocolStreamError

if TYPE_CHECKING:
    import httpx2

_log = logging.getLogger(__name__)

RETRY_BASE_DELAY = 0.5  # 第一次重试前等的秒数，之后每次翻倍
RETRY_MAX_DELAY = 8.0  # 指数退避的上限
RETRY_AFTER_CAP = 30.0  # 服务端 retry-after 要求再久，也最多等这么多秒
CONNECT_TIMEOUT = 30.0  # 建立连接的上限：Endpoint.timeout 是为长时间生成准备的，建连不该等那么久
ERROR_BODY_LIMIT = 64 * 1024  # 错误响应正文最多读这么多字节
MAX_SSE_LINE_BYTES = 64 * 1024 * 1024  # 单行 SSE 数据的上限，防止异常服务端撑爆内存
_TEXT_LIMIT = 300  # 正文不是可识别的 JSON 错误时，截取的字符数
_MESSAGE_LIMIT = 1000  # JSON 里给出的错误信息也不会无限长

# 重试前的等待；测试里替换成不真正睡眠的版本
_sleep = asyncio.sleep

_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def new_client(endpoint: Endpoint) -> httpx2.AsyncClient:
    """按端点的代理与超时创建 HTTP 客户端；调用方负责关闭。"""
    import httpx2

    timeout = httpx2.Timeout(endpoint.timeout, connect=min(endpoint.timeout, CONNECT_TIMEOUT))
    try:
        return httpx2.AsyncClient(
            proxy=endpoint.proxy or None, trust_env=endpoint.trust_env, timeout=timeout
        )
    except Exception as exc:
        # 代理缺协议头、端口不是数字、缺 SOCKS 依赖等填写问题；异常类型随 HTTP 库而异
        raise ProtocolError(f"代理设置不可用：{_one_line(str(exc), _TEXT_LIMIT)}") from exc


def describe_transport_error(exc: BaseException) -> str:
    """把 HTTP 库的异常说成一句中文；这类异常自带的说明经常是空的。"""
    import httpx2

    detail = _one_line(str(exc), _TEXT_LIMIT)
    if isinstance(exc, httpx2.ConnectTimeout):
        return "连接超时"
    if isinstance(exc, httpx2.ReadTimeout):
        return "等待服务器数据超时"
    if isinstance(exc, httpx2.TimeoutException):
        return "请求超时"
    if isinstance(exc, httpx2.UnsupportedProtocol | httpx2.InvalidURL):
        label = "API 地址不合法"
    elif isinstance(exc, httpx2.LocalProtocolError):
        label = "请求无法发出"
    elif isinstance(exc, httpx2.ProxyError):
        label = "代理连接失败"
    elif isinstance(exc, httpx2.ConnectError):
        label = "无法连接到服务器"
    elif isinstance(exc, httpx2.RemoteProtocolError):
        label = "服务器提前断开了连接"
    elif isinstance(exc, httpx2.NetworkError):
        label = "连接中断"
    elif isinstance(exc, httpx2.DecodingError):
        label = "响应内容解码失败"
    elif isinstance(exc, httpx2.HTTPError | OSError):
        label = "网络错误"
    else:
        label = "请求无法发出"
    return f"{label}（{detail}）" if detail else label


def _one_line(text: str, limit: int) -> str:
    """压成一行并限制长度。"""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit] + "…"


def _message_in(data: Any) -> str:
    """在已解析的 JSON 里找错误说明：error.message、error（字符串）、message、detail。"""
    if isinstance(data, list) and data:  # Gemini 的错误有时包在只有一个元素的列表里
        data = data[0]
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message
    elif isinstance(error, str) and error.strip():
        return error
    for key in ("message", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list | dict) and value:  # FastAPI 的校验错误是一个列表
            return json.dumps(value, ensure_ascii=False)
    return ""


def error_message(raw: bytes | str) -> str:
    """从错误响应的正文里提取一行说明；正文为空时返回空串。

    依次尝试 JSON 的 error.message、error（字符串）、message、detail；都没有时，
    HTML 页面取标题，其余取正文的前 300 个字符。
    """
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    text = text.strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    found = _message_in(data)
    if found:
        return _one_line(found, _MESSAGE_LIMIT)
    if text.startswith("<"):  # 网关、CDN 的报错页：标题比一堆标签有用
        title = _HTML_TITLE.search(text)
        if title and title.group(1).strip():
            return _one_line(title.group(1), _TEXT_LIMIT)
    return _one_line(text, _TEXT_LIMIT)


async def read_limited(response: httpx2.Response, limit: int = ERROR_BODY_LIMIT) -> bytes:
    """读取响应正文的前 limit 个字节；读的过程中再出错也只返回已经读到的部分。"""
    import httpx2

    chunks: list[bytes] = []
    size = 0
    try:
        async with aclosing(response.aiter_bytes()) as stream:
            async for chunk in stream:
                chunks.append(chunk)
                size += len(chunk)
                if size >= limit:
                    break
    except (httpx2.HTTPError, OSError):
        pass
    return b"".join(chunks)[:limit]


async def _status_error(response: httpx2.Response) -> ProtocolError:
    """把非 2xx 响应转成 ProtocolError（会读取有限长度的正文来提取说明）。"""
    status = response.status_code
    detail = error_message(await read_limited(response)) or response.reason_phrase
    location = response.headers.get("location", "")
    if 300 <= status < 400 and location:
        # 不自动跟随重定向：x-api-key 之类的自定义鉴权头会被原样带到新地址
        detail = f"服务器要求重定向到 {location}，请检查 API 地址"
    message = f"API 请求失败（HTTP {status}）"
    if detail:
        message += f"：{detail}"
    return ProtocolError(message, status_code=status)


def _retry_after(response: httpx2.Response) -> float | None:
    """服务端用数值型 retry-after 要求的等待秒数（封顶）；没有或不是正数时返回 None。"""
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return min(seconds, RETRY_AFTER_CAP) if seconds > 0 else None


async def send(
    client: httpx2.AsyncClient,
    endpoint: Endpoint,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, str] | None = None,
    body: Any = None,
    retry_stats: dict[str, int] | None = None,
    on_sent: Callable[[dict[str, Any], bool], None] | None = None,
    on_started: Callable[[Any], None] | None = None,
) -> httpx2.Response:
    """发出请求，返回 2xx 响应；正文还没有读，调用方负责 ``aclose()``。

    连接错误、超时、HTTP 429 与 5xx 按指数退避重试，服务端给了数值型 retry-after
    就按它等，最多重试 ``endpoint.max_retries`` 次；其余错误立即失败。
    失败一律抛 ProtocolError。
    """
    import httpx2

    if not url.lower().startswith(("http://", "https://")):
        raise ProtocolError(f"API 地址不合法（需要以 http:// 或 https:// 开头）：{url}")
    content: bytes | None = None
    if body is not None:
        try:
            # 自己序列化：工具输出里偶尔会有孤立的代理字符，直接按 UTF-8 编码会抛异常，
            # 整个会话就再也发不出去了，这里把它们替换掉
            content = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        except (TypeError, ValueError) as exc:
            raise ProtocolError(f"请求内容无法序列化：{exc}") from exc

    attempt = 0
    while True:
        retry_after: float | None = None
        cause: BaseException | None = None
        try:
            request = client.build_request(
                method, url, headers=headers, params=params, content=content
            )
            if on_started is not None:
                on_started(request)
            response = await client.send(request, stream=True)
        except (
            httpx2.InvalidURL,
            httpx2.UnsupportedProtocol,
            httpx2.LocalProtocolError,
            ValueError,  # 请求头里有非法字符等：重试没有意义
            TypeError,
        ) as exc:
            raise ProtocolError(f"API 请求失败：{describe_transport_error(exc)}") from exc
        except (httpx2.TransportError, OSError) as exc:
            failure = ProtocolError(
                f"API 请求失败：{describe_transport_error(exc)}", retryable=True
            )
            cause = exc
        except httpx2.HTTPError as exc:
            raise ProtocolError(f"API 请求失败：{describe_transport_error(exc)}") from exc
        else:
            if on_sent is not None and isinstance(body, dict):
                on_sent(body, response.is_success)
            if response.is_success:
                return response
            try:
                failure = await _status_error(response)
                retry_after = _retry_after(response)
            finally:
                await response.aclose()
        if not failure.retryable or attempt >= max(endpoint.max_retries, 0):
            raise failure from cause
        delay = retry_after
        if delay is None:
            delay = min(RETRY_BASE_DELAY * 2**attempt, RETRY_MAX_DELAY)
        attempt += 1
        if retry_stats is not None:
            retry_stats["retry_count"] = retry_stats.get("retry_count", 0) + 1
            retry_stats["retry_backoff_ms"] = retry_stats.get("retry_backoff_ms", 0) + round(
                delay * 1000
            )
        _log.warning(
            "模型接口请求失败，%.1fs 后重试（第 %d 次）：%s",
            delay,
            attempt,
            "<redacted>" if on_sent is not None else failure,
        )
        await _sleep(delay)


async def get_json(
    client: httpx2.AsyncClient,
    endpoint: Endpoint,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, str] | None = None,
) -> Any:
    """GET 一个 JSON 接口（带同样的重试规则）并返回解析结果。"""
    import httpx2

    response = await send(client, endpoint, "GET", url, headers=headers, params=params)
    try:
        raw = await response.aread()
    except (httpx2.HTTPError, OSError) as exc:
        raise ProtocolError(
            f"API 请求失败：{describe_transport_error(exc)}", retryable=True
        ) from exc
    finally:
        await response.aclose()
    try:
        return json.loads(raw)
    except ValueError as exc:
        detail = error_message(raw) or "空响应"
        raise ProtocolError(f"接口返回的不是 JSON：{detail}") from exc


@dataclass(frozen=True)
class SSEEvent:
    """一条 Server-Sent Event：``event:`` 给出的类型（可能为空）和拼好的 ``data:``。"""

    event: str
    data: str


class SSEDecoder:
    """增量 SSE 解码器：喂进原始字节块，吐出完整的事件。

    直接在字节上按 ``\\n`` / ``\\r\\n`` / ``\\r`` 切行，而不用 ``response.aiter_lines()``：
    后者遵循 ``str.splitlines``，会把 JSON 字符串里未转义的 U+2028、U+0085 等字符也当成
    换行，把一条事件切碎；它还对单行长度设了 1 MiB 的上限。
    """

    def __init__(self, max_line_bytes: int = MAX_SSE_LINE_BYTES) -> None:
        self._max_line_bytes = max_line_bytes
        self._partial: list[bytes] = []  # 还没等到换行符的半行
        self._partial_size = 0
        self._trailing_cr = False  # 上一块以 \r 结尾：留到下一块，看后面是否跟着 \n
        self._first_line = True
        self._event = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        """喂入一块字节，返回这一块里凑齐的事件。"""
        if self._trailing_cr:
            chunk = b"\r" + chunk
            self._trailing_cr = False
        if chunk.endswith(b"\r"):
            self._trailing_cr = True
            chunk = chunk[:-1]
        events: list[SSEEvent] = []
        for piece in chunk.splitlines(keepends=True):
            if piece.endswith((b"\n", b"\r")):
                line = b"".join((*self._partial, piece.rstrip(b"\r\n")))
                self._partial.clear()
                self._partial_size = 0
                event = self._line(line)
                if event is not None:
                    events.append(event)
                continue
            # 只可能是这一块的最后一段：这一行还没结束
            self._partial.append(piece)
            self._partial_size += len(piece)
            if self._partial_size > self._max_line_bytes:
                raise ProtocolStreamError(
                    f"API 流式响应异常：单行数据超过 {self._max_line_bytes} 字节"
                )
        return events

    def flush(self) -> list[SSEEvent]:
        """流结束时调用：有的服务端最后一个事件后面不跟空行，这里把它补发出来。"""
        events: list[SSEEvent] = []
        if self._partial or self._trailing_cr:
            line = b"".join(self._partial)
            self._partial.clear()
            self._partial_size = 0
            self._trailing_cr = False
            event = self._line(line)
            if event is not None:
                events.append(event)
        event = self._dispatch()
        if event is not None:
            events.append(event)
        return events

    def _line(self, raw: bytes) -> SSEEvent | None:
        """处理一行；空行表示一个事件结束。"""
        line = raw.decode("utf-8", "replace")
        if self._first_line:
            self._first_line = False
            line = line.removeprefix("\ufeff")  # 流开头可能带 BOM
        if not line:
            return self._dispatch()
        if line.startswith(":"):  # 注释行，常用作保活
            return None
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")  # 冒号后面的第一个空格不算内容
        if name == "event":
            self._event = value
        elif name == "data":
            self._data.append(value)
        return None  # id、retry 和不认识的字段都用不上

    def _dispatch(self) -> SSEEvent | None:
        """凑成一个事件并清空缓冲；没有 data 的事件按规范丢弃。"""
        event, data = self._event, self._data
        self._event, self._data = "", []
        if not data:
            return None
        return SSEEvent(event=event, data="\n".join(data))
