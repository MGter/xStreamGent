"""协议适配层的公共定义：接口种类、端点配置、异常，以及各种类的 URL 与请求头规则。

这里不导入任何 HTTP 库，也不导入 xsgent.llm，设置页等只需要常量和 URL 规则的地方
可以放心引用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

# 支持的接口种类；openai-chat 的对话请求仍由 llm.py 里的 OpenAI SDK 负责，这里只管它的模型列表
API_KINDS: tuple[str, ...] = ("openai-chat", "openai-responses", "anthropic", "gemini")

# 设置页展示用的名字
API_LABELS: dict[str, str] = {
    "openai-chat": "OpenAI Chat Completions",
    "openai-responses": "OpenAI Responses",
    "anthropic": "Anthropic Messages",
    "gemini": "Gemini API",
}

# API 地址留空时使用的官方地址
DEFAULT_BASE_URLS: dict[str, str] = {
    "openai-chat": "https://api.openai.com/v1",
    "openai-responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

# 思考强度（Endpoint.reasoning_effort）的可选值，从不思考到最强；None 表示不发任何相关参数
REASONING_EFFORTS: tuple[str, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)

# 用“思考预算”表达强度的协议（Anthropic、Gemini 2.x）里，各档对应的 token 数
THINKING_BUDGETS: dict[str, int] = {
    "minimal": 1024,
    "low": 4096,
    "medium": 10000,
    "high": 20000,
    "xhigh": 32000,
    "max": 48000,
    "ultra": 48000,
    "persistent": 48000,
}

# Anthropic 要求每个请求都带的接口版本；第三方兼容网关普遍只认这个值。
# 需要别的版本时用 Endpoint.headers 覆盖。
ANTHROPIC_VERSION = "2023-06-01"

# Gemini 地址里的版本段：v1、v1beta、v1alpha、v1beta1 ……
_VERSION_SEGMENT = re.compile(r"^v\d+[a-z0-9]*$")


@dataclass(frozen=True)
class Endpoint:
    """一个模型接口的连接参数。"""

    api: str  # API_KINDS 之一
    base_url: str  # 留空时用 DEFAULT_BASE_URLS 里的官方地址
    api_key: str = field(repr=False)  # 不进 repr，免得跟着日志泄露
    model: str = ""  # 这个接口上的模型 id（不带任何前缀）
    proxy: str | None = None
    trust_env: bool = True
    timeout: float = 600.0  # 秒；同时也是流式响应里两块数据之间允许的最长间隔
    max_retries: int = 4  # 建连阶段的重试次数（连接错误、超时、429、5xx）
    max_output_tokens: int | None = None
    # 额外的请求头，最后应用，可以覆盖默认值；可能带密钥，同样不进 repr
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    # 思考强度：REASONING_EFFORTS 之一；None（默认）不发任何相关参数，由服务端决定
    reasoning_effort: str | None = None
    # off 档位发送的 API 参数值；None 沿用各协议默认值，"omit" 表示省略思考字段
    reasoning_off_value: str | None = None
    # 实验性 Anthropic Cache Write 门禁；always 保持默认，min_chars_gated 仅按字符阈值。
    cache_write_gate: str = "always"
    cache_write_min_chars: int = 4096


def reasoning_effort(endpoint: Endpoint) -> str | None:
    """端点配置的思考强度；没有配置、或者不是已知取值时返回 None。"""
    value = endpoint.reasoning_effort
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if value in REASONING_EFFORTS else None


def is_retryable_status(status_code: int | None) -> bool:
    """限流（429）和服务端错误（5xx）等一等再试可能成功；其余状态码重试只会重复失败。"""
    return status_code is not None and (status_code == 429 or status_code >= 500)


class ProtocolError(Exception):
    """请求在读到任何流数据之前失败。

    ``str(exc)`` 是给用户看的一行中文说明，例如
    “API 请求失败（HTTP 401）：invalid x-api-key”或“API 请求失败：连接超时”。
    """

    status_code: int | None  # 有 HTTP 状态码时带上，供 xsgent.errors.classify_error 判断
    retryable: bool  # 连接中断、超时、429、5xx 为 True；参数或鉴权错误为 False

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = is_retryable_status(status_code) if retryable is None else retryable


class ProtocolStreamError(ProtocolError):
    """流已经开始之后的失败：连接中途断开，或者流里出现了错误事件。"""


def check_kind(api: str) -> None:
    """不认识的接口种类直接报错（属于调用方的编程错误，不是网络问题）。"""
    if api not in API_KINDS:
        raise ValueError(f"不支持的接口类型：{api}")


def normalize_base_url(api: str, base_url: str) -> str:
    """整理 API 地址：去掉首尾空白和结尾的斜杠，留空用官方地址；Gemini 缺版本段时补 /v1beta。"""
    check_kind(api)
    base = base_url.strip().rstrip("/") or DEFAULT_BASE_URLS[api]
    if api == "gemini":
        segments = urlsplit(base).path.split("/")
        if not any(_VERSION_SEGMENT.match(segment) for segment in segments):
            base += "/v1beta"
    return base


def _anthropic_root(base: str) -> str:
    """Anthropic 的接口都在 /v1 下：地址已经以 /v1 结尾就不再重复加。"""
    return base if base.endswith("/v1") else f"{base}/v1"


def chat_url(api: str, base_url: str, model: str = "") -> str:
    """对话请求的完整 URL。Gemini 的模型名在路径里，其余种类用不到 model。"""
    base = normalize_base_url(api, base_url)
    if api == "anthropic":
        return f"{_anthropic_root(base)}/messages"
    if api == "gemini":
        name = quote(model.strip().removeprefix("models/"))
        return f"{base}/models/{name}:streamGenerateContent?alt=sse"
    if api == "openai-responses":
        return f"{base}/responses"
    return f"{base}/chat/completions"


def models_url(api: str, base_url: str) -> str:
    """模型列表接口的 URL。"""
    base = normalize_base_url(api, base_url)
    if api == "anthropic":
        return f"{_anthropic_root(base)}/models"
    return f"{base}/models"


def describe_endpoint_url(api: str, base_url: str) -> str:
    """对话请求实际会访问的 URL，给设置页展示；Gemini 的模型名用 ``{model}`` 占位。"""
    if api == "gemini":
        return f"{normalize_base_url(api, base_url)}/models/{{model}}:streamGenerateContent?alt=sse"
    return chat_url(api, base_url)


def request_headers(endpoint: Endpoint, *, json_body: bool) -> dict[str, str]:
    """组装请求头（名字一律小写）：各种类的鉴权头，加上 Endpoint.headers 里的额外项。

    密钥留空时不带鉴权头——本地网关常常不需要密钥。
    """
    key = endpoint.api_key.strip()
    headers: dict[str, str] = {}
    if endpoint.api == "anthropic":
        # 只用 x-api-key，不同时带 Authorization：两个头并存时有的网关会按错误的方式鉴权
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if key:
            headers["x-api-key"] = key
    elif endpoint.api == "gemini":
        if key:
            headers["x-goog-api-key"] = key
    elif key:
        headers["authorization"] = f"Bearer {key}"
    if json_body:
        headers["content-type"] = "application/json"
    for name, value in endpoint.headers:
        headers[name.strip().lower()] = value
    return headers
