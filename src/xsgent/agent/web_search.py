"""联网搜索工具 web_search：默认接入 DeepSeek Search API，也可配置
Tavily / Brave / Serper / SearXNG。

默认不注册；在 ``~/.xsgent/config.toml`` 配置 ``[web_search]`` 或设置
``XSGENT_WEB_SEARCH_*`` 环境变量后，``workspace_registry`` 会注册 ``web_search``。
它是只读工具（不读也不写工作区），可以与其他只读调用并发执行。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from xsgent.agent.output_filter import redact
from xsgent.agent.result_tools import save_spill, spill_notice, spill_output
from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry, truncate_output
from xsgent.config import WebSearchConfig

if TYPE_CHECKING:
    from collections.abc import Mapping

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SNIPPET_CHARS = 500


class WebSearchArgs(BaseModel):
    """联网搜索网页，返回标题、链接与摘要。"""

    query: str = Field(min_length=1, max_length=500, description="搜索关键词或问题")
    topic: str | None = Field(
        None, max_length=200, description="同一研究主题换关键词时沿用相同主题名，默认使用查询词"
    )
    continue_reason: str | None = Field(
        None, max_length=500, description="达到软预算后说明还缺什么证据、为何继续搜索"
    )
    max_results: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="最多返回几条结果；默认使用配置里的 max_results（一般 5 条）",
    )


@dataclass(frozen=True)
class SearchHit:
    """一条网页搜索结果。"""

    title: str
    url: str
    snippet: str = ""


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    json_body: Mapping[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, bytes]:
    """发一次 HTTP 请求并返回 (状态码, 响应体)；网络层失败抛 ToolError。

    单独抽成模块级函数，测试里可以直接替换，不发真实网络请求。
    """
    data = None
    request_headers = {"Accept": "application/json", "User-Agent": "xsgent/0.1"}
    if headers:
        request_headers.update(headers)
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_RESPONSE_BYTES) if exc.fp is not None else b""
        return int(exc.code), body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolError(f"网页搜索请求失败：{exc}") from exc


def _decode(status: int, body: bytes) -> dict[str, Any]:
    if status in (401, 403):
        raise ToolError(f"网页搜索鉴权失败（HTTP {status}），请检查 API key 是否正确")
    if status == 402:
        raise ToolError("网页搜索账号余额不足（HTTP 402），请充值后再试")
    if status == 408:
        raise ToolError("网页搜索读取请求超时（HTTP 408），请稍后重试")
    if status == 429:
        raise ToolError("网页搜索被限流（HTTP 429），请稍后重试")
    if status >= 500:
        raise ToolError(f"网页搜索服务暂时不可用（HTTP {status}），请稍后重试")
    text = body.decode("utf-8", errors="replace")
    if status < 200 or status >= 300:
        detail = text.strip()[:300]
        raise ToolError(f"网页搜索失败（HTTP {status}）：{detail or '无响应内容'}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError(f"网页搜索返回的不是合法 JSON：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise ToolError("网页搜索返回格式不正确：顶层不是 JSON 对象")
    return data


def _as_hits(
    items: object,
    *,
    title_key: str,
    url_key: str,
    snippet_key: str | tuple[str, ...],
) -> list[SearchHit]:
    if not isinstance(items, list):
        return []
    snippet_keys = (snippet_key,) if isinstance(snippet_key, str) else snippet_key
    hits: list[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get(url_key)
        if not isinstance(url, str) or not url:
            continue
        title = item.get(title_key)
        snippet: object = None
        for key in snippet_keys:
            candidate = item.get(key)
            if isinstance(candidate, str) and candidate.strip():
                snippet = candidate
                break
        hits.append(
            SearchHit(
                title=str(title).strip() if title is not None else url,
                url=url,
                snippet=str(snippet).strip() if snippet is not None else "",
            )
        )
    return hits


def _search_deepseek(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    """DeepSeek Search API: POST {base_url}/v1/tools/search，Bearer 鉴权。"""
    api_key = config.api_key.get_secret_value() if config.api_key is not None else ""
    status, body = _http_request(
        f"{config.base_url}/v1/tools/search",
        method="POST",
        headers={"Authorization": f"Bearer {api_key}"},
        json_body={"query": query, "count": limit, "need_content": False},
        timeout=config.timeout_seconds,
    )
    data = _decode(status, body)
    return _as_hits(
        data.get("results"),
        title_key="title",
        url_key="url",
        snippet_key=("summary", "snippet", "content"),
    )[:limit]


def _search_tavily(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    api_key = config.api_key.get_secret_value() if config.api_key is not None else ""
    status, body = _http_request(
        f"{config.base_url}/search",
        method="POST",
        headers={"Authorization": f"Bearer {api_key}"},
        json_body={
            "api_key": api_key,
            "query": query,
            "max_results": limit,
            "search_depth": "basic",
            "include_answer": False,
        },
        timeout=config.timeout_seconds,
    )
    data = _decode(status, body)
    return _as_hits(data.get("results"), title_key="title", url_key="url", snippet_key="content")[
        :limit
    ]


def _search_brave(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    api_key = config.api_key.get_secret_value() if config.api_key is not None else ""
    query_string = urllib.parse.urlencode({"q": query, "count": limit})
    status, body = _http_request(
        f"{config.base_url}/res/v1/web/search?{query_string}",
        headers={"X-Subscription-Token": api_key},
        timeout=config.timeout_seconds,
    )
    data = _decode(status, body)
    web = data.get("web")
    items = web.get("results") if isinstance(web, dict) else None
    return _as_hits(items, title_key="title", url_key="url", snippet_key="description")[:limit]


def _search_serper(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    api_key = config.api_key.get_secret_value() if config.api_key is not None else ""
    status, body = _http_request(
        f"{config.base_url}/search",
        method="POST",
        headers={"X-API-KEY": api_key},
        json_body={"q": query, "num": limit},
        timeout=config.timeout_seconds,
    )
    data = _decode(status, body)
    return _as_hits(data.get("organic"), title_key="title", url_key="link", snippet_key="snippet")[
        :limit
    ]


def _search_searxng(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    query_string = urllib.parse.urlencode({"q": query, "format": "json"})
    status, body = _http_request(
        f"{config.base_url}/search?{query_string}",
        timeout=config.timeout_seconds,
    )
    data = _decode(status, body)
    return _as_hits(data.get("results"), title_key="title", url_key="url", snippet_key="content")[
        :limit
    ]


_SEARCHERS = {
    "deepseek": _search_deepseek,
    "tavily": _search_tavily,
    "brave": _search_brave,
    "serper": _search_serper,
    "searxng": _search_searxng,
}


def _fetch(config: WebSearchConfig, query: str, max_results: int | None) -> list[SearchHit]:
    cleaned = query.strip()
    if not cleaned:
        raise ToolError("网页搜索的 query 不能为空")
    limit = max(1, min(max_results or config.max_results, 10))
    searcher = _SEARCHERS.get(config.provider)
    if searcher is None:
        raise ToolError(f"不支持的网页搜索提供方：{config.provider}")
    return searcher(config, cleaned, limit)


def _format_hits(
    config: WebSearchConfig,
    cleaned: str,
    hits: list[SearchHit],
    *,
    full: bool = False,
    detail_limit: int | None = None,
) -> str:
    if not hits:
        return f"没有找到与「{cleaned}」相关的网页结果。"
    lines = [f"网页搜索：{cleaned}（{config.provider}，共 {len(hits)} 条）"]
    for index, hit in enumerate(hits, start=1):
        if detail_limit is not None and index == detail_limit + 1:
            lines.append("其余新增来源（摘要见原文）")
        lines.append(f"{index}. {hit.title or hit.url}")
        lines.append(f"   {hit.url}")
        if hit.snippet and (detail_limit is None or index <= detail_limit):
            snippet = hit.snippet if full else " ".join(hit.snippet.split())[:MAX_SNIPPET_CHARS]
            lines.append(f"   {snippet}")
    return "\n".join(lines)


def search_web(config: WebSearchConfig, query: str, *, max_results: int | None = None) -> str:
    """同步调用保留原来的无状态输出。"""
    return truncate_output(_format_hits(config, query.strip(), _fetch(config, query, max_results)))


def _threshold(name: str, default: int) -> int:
    try:
        value = int(os.getenv(f"XSGENT_WEB_SEARCH_{name}", str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _url_key(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return url.strip()
    if not parts.hostname:
        return url.strip()
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}.get(parts.scheme):
        host += f":{port}"
    query = "&".join(
        item
        for item in parts.query.split("&")
        if not item.lower().startswith(("utm_", "gclid=", "fbclid="))
    )
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path.rstrip("/"), query, ""))


@dataclass
class _SessionSearch:
    seen: set[str] = field(default_factory=set)
    streaks: dict[str, int] = field(default_factory=dict)
    calls: int = 0

    def record(self, args: WebSearchArgs, hits: list[SearchHit]) -> tuple[list[SearchHit], str]:
        fresh = []
        for hit in hits:
            key = _url_key(hit.url)
            if key not in self.seen:
                self.seen.add(key)
                fresh.append(hit)
        self.calls += 1
        topic = " ".join(((args.topic or "").strip() or args.query).casefold().split())
        low = len(fresh) < _threshold("MIN_NEW_URLS", 1)
        streak = self.streaks.get(topic, 0) + 1 if low else 0
        self.streaks[topic] = streak
        notes = [
            f"本会话第 {self.calls} 次搜索，新增 {len(fresh)} 条，"
            f"重复 {len(hits) - len(fresh)} 条，累计 {len(self.seen)} 个唯一 URL。"
        ]
        if streak >= _threshold("LOW_YIELD_STREAK", 3):
            notes.append(
                f"主题「{topic}」连续 {streak} 次低收益，建议收敛，基于现有证据作答或更换信息源。"
            )
        if self.calls % _threshold("SUMMARY_INTERVAL", 10) == 0:
            notes.append("请做阶段总结，列出已确认事实、来源和剩余疑点。")
        if self.calls >= _threshold("REASON_AFTER", 20):
            notes.append(
                "已达软预算，"
                + (
                    "本次已提供继续理由。"
                    if (args.continue_reason or "").strip()
                    else "如需继续，请在 continue_reason 中说明继续理由。"
                )
            )
        return fresh, "\n".join(notes)


def register_web_search_tool(registry: ToolRegistry, config: WebSearchConfig | None) -> None:
    """配置了网页搜索时，把 web_search 注册进工具表（重复调用是幂等的）。"""
    if config is None or registry.get("web_search") is not None:
        return

    sessions: dict[object, _SessionSearch] = {}
    lock = threading.Lock()

    def run(args: WebSearchArgs, context: ToolContext) -> str:
        hits = _fetch(config, args.query, args.max_results)
        query = args.query.strip()
        raw = redact(_format_hits(config, query, hits, full=True))
        limit = _threshold("DETAIL_LIMIT", 3)
        try:
            notice = spill_notice(save_spill(context, raw), len(raw.splitlines()))
        except OSError:
            notice = "原文留底失败。"
            limit = len(hits)
        # 网络与磁盘操作不持锁。按完成顺序原子更新去重集合与预算。
        key = context.spill_dir or context.files or context.root
        with lock:
            state = sessions.setdefault(key, _SessionSearch())
            fresh, summary = state.record(args, hits)
        details = (
            _format_hits(config, query, fresh, detail_limit=limit)
            if fresh or not hits
            else "本次结果均已出现。"
        )
        return spill_output(
            f"{summary}\n{notice}\n新增结果\n{details}", context, already_spilled=True
        )

    async def handler(args: WebSearchArgs, context: ToolContext) -> str:
        return await asyncio.to_thread(run, args, context)

    registry.register(
        Tool(
            name="web_search",
            description=(
                f"联网搜索网页（提供方：{config.provider}），返回标题、链接与摘要。"
                "需要最新信息、官方文档或仓库之外的知识时使用；同一主题请保持 topic 一致。"
                "回答里引用来源链接，不要把摘要当成已经验证过的事实。"
            ),
            args_model=WebSearchArgs,
            handler=handler,
            read_only=True,
        )
    )
