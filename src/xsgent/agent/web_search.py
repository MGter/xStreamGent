"""联网搜索工具 web_search：默认接入 DeepSeek Search API，也可配置
Tavily / Brave / Serper / SearXNG。

默认不注册；在 ``~/.xsgent/config.toml`` 配置 ``[web_search]`` 或设置
``XSGENT_WEB_SEARCH_*`` 环境变量后，``workspace_registry`` 会注册 ``web_search``
（DeepSeek 提供方且 ``fetch=true`` 时同时注册 ``web_fetch``）。
它们都是只读工具（不读也不写工作区），可以与其他只读调用并发执行。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.parse
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from xsgent.agent.output_filter import redact
from xsgent.agent.result_tools import save_spill, spill_notice, spill_output
from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry, truncate_output
from xsgent.agent.web_async import WebAsyncContext, WebAsyncOutcome
from xsgent.agent.web_common import (
    EXTERNAL_WEB_CONTENT_NOTICE,
    MAX_RESPONSE_BYTES,
    MAX_SNIPPET_CHARS,
    SearchHit,
    SearchRateLimiter,
    as_hits,
    bounded_question,
    decode_json,
    format_hits,
    http_request,
    merge_round_robin,
    messages_endpoint,
    normalize_queries,
    search_endpoint,
    url_key,
)
from xsgent.agent.web_common import (
    search_web as _search_web_common,
)
from xsgent.agent.web_digest import WebDigestRuntime, digest_web_results
from xsgent.config import DEFAULT_WEB_SEARCH_MODEL, WebSearchConfig

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "MAX_RESPONSE_BYTES",
    "MAX_SNIPPET_CHARS",
    "SearchHit",
    "WebSearchArgs",
    "register_web_search_tool",
    "register_web_tools",
    "search_web",
]


class WebSearchArgs(BaseModel):
    """联网搜索网页，返回标题、链接与摘要。"""

    query: str | None = Field(
        default=None,
        max_length=500,
        description="单个搜索关键词或问题（与 queries 至少提供一个）",
    )
    queries: list[str] | None = Field(
        default=None,
        description="多个搜索关键词并发执行（最多 search_max_queries 条，与 query 至少提供一个）",
    )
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
        description="最多返回几条结果；默认使用配置里的 max_results（与配置取较小值）",
    )
    wait: bool = Field(
        default=True,
        description=(
            "是否同步等待结果；false 时立即返回 job_id 并在后台完成检索与裁剪，"
            "完成后经 web_result 信封自动回注到当前发起方上下文"
        ),
    )


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    json_body: Mapping[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, bytes]:
    """发一次 HTTP 请求并返回 (状态码, 响应体)；保留模块级入口便于测试替换。"""
    return http_request(
        url,
        method=method,
        headers=headers,
        json_body=json_body,
        timeout=timeout,
    )


def _decode(status: int, body: bytes, *, endpoint: str = "") -> dict[str, Any]:
    """解析 HTTP 响应为 JSON 对象；保留模块级入口。"""
    return decode_json(status, body, endpoint=endpoint)


def _as_hits(
    items: object,
    *,
    title_key: str,
    url_key: str,
    snippet_key: str | tuple[str, ...],
) -> list[SearchHit]:
    return as_hits(items, title_key=title_key, url_key=url_key, snippet_key=snippet_key)


def _parse_deepseek_results(data: dict[str, Any], *, endpoint: str = "") -> list[SearchHit]:
    """严格校验 DeepSeek Search API 响应并映射为 SearchHit 列表。"""
    suffix = f"（{endpoint}）" if endpoint else ""
    results = data.get("results")
    if not isinstance(results, list):
        raise ToolError(f"DeepSeek 官方接口返回格式不正确：results 必须是数组{suffix}")
    hits: list[SearchHit] = []
    for item in results:
        if not isinstance(item, dict):
            raise ToolError(f"DeepSeek 官方接口返回格式不正确：results 项必须是对象{suffix}")
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ToolError(f"DeepSeek 官方接口返回格式不正确：url 必须是非空字符串{suffix}")
        title = item.get("title")
        if not isinstance(title, str):
            raise ToolError(f"DeepSeek 官方接口返回格式不正确：title 必须是字符串{suffix}")
        snippet = item.get("snippet")
        if not isinstance(snippet, str):
            raise ToolError(f"DeepSeek 官方接口返回格式不正确：snippet 必须是字符串{suffix}")
        summary: str | None = None
        if "summary" in item:
            raw_summary = item.get("summary")
            if not isinstance(raw_summary, str):
                raise ToolError(f"DeepSeek 官方接口返回格式不正确：summary 必须是字符串{suffix}")
            summary = raw_summary
        date = item.get("date")
        if date is not None and not isinstance(date, str):
            raise ToolError(f"DeepSeek 官方接口返回格式不正确：date 必须是字符串或 null{suffix}")
        chosen_snippet = summary.strip() if summary and summary.strip() else snippet.strip()
        published_at = date.strip() if isinstance(date, str) and date.strip() else None
        hits.append(
            SearchHit(
                title=title.strip() or url.strip(),
                url=url.strip(),
                snippet=chosen_snippet,
                published_at=published_at,
            )
        )
    return hits


def _search_deepseek_api(
    config: WebSearchConfig,
    query: str,
    limit: int,
    *,
    ori_question: str | None = None,
) -> list[SearchHit]:
    return _execute_search_request(config, query, limit, ori_question=ori_question)


def _parse_deepseek_official_response(
    data: dict[str, Any], *, endpoint: str = ""
) -> list[SearchHit]:
    """严格解析 DeepSeek native Messages 搜索响应，只认 web_search_tool_result 块。"""
    del endpoint
    content = data.get("content")
    if not isinstance(content, list):
        raise ToolError(
            "DeepSeek 原生搜索响应中没有 web_search_tool_result 块（请求可能未触发服务端搜索）"
        )
    cited_exact: dict[str, str] = {}
    cited_by_key: dict[str, str] = {}
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        citations = block.get("citations")
        if not isinstance(citations, list):
            continue
        for cite in citations:
            if not isinstance(cite, dict):
                continue
            raw_url = cite.get("url")
            cited_text = cite.get("cited_text")
            if (
                isinstance(raw_url, str)
                and raw_url.strip()
                and isinstance(cited_text, str)
                and cited_text.strip()
            ):
                clean_url = raw_url.strip()
                clean_text = cited_text.strip()
                cited_exact.setdefault(clean_url, clean_text)
                cited_by_key.setdefault(url_key(clean_url), clean_text)

    found_tool_result = False
    hits: list[SearchHit] = []
    seen_keys: set[str] = set()
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "web_search_tool_result":
            continue
        items = block.get("content")
        if not isinstance(items, list):
            raise ToolError("DeepSeek 原生搜索响应的工具结果必须为数组")
        found_tool_result = True
        for item in items:
            if not isinstance(item, dict) or item.get("type") != "web_search_result":
                raise ToolError("DeepSeek 原生搜索响应含无效或错误结果")
            raw_url = item.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ToolError("DeepSeek 原生搜索响应含无效链接")
            url = raw_url.strip()
            dedup_key = url_key(url)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            raw_title = item.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else url
            raw_snippet = item.get("snippet")
            snippet = raw_snippet.strip() if isinstance(raw_snippet, str) else ""
            if not snippet:
                snippet = cited_exact.get(url) or cited_by_key.get(dedup_key) or ""
            raw_age = item.get("page_age")
            published_at = raw_age.strip() if isinstance(raw_age, str) and raw_age.strip() else None
            hits.append(
                SearchHit(
                    title=title,
                    url=url,
                    snippet=snippet,
                    published_at=published_at,
                )
            )
    if not found_tool_result:
        raise ToolError(
            "DeepSeek 原生搜索响应中没有 web_search_tool_result 块（请求可能未触发服务端搜索）"
        )
    return hits


@dataclass(frozen=True)
class SearchRequest:
    method: str
    url: str
    headers: dict[str, str]
    json_body: dict[str, Any] | None = None


def build_search_request(
    config: WebSearchConfig,
    query: str,
    limit: int,
    *,
    ori_question: str | None = None,
) -> SearchRequest:
    """Build the actual provider request used by both runtime and source probes."""
    provider = config.provider
    api_key = config.api_key.get_secret_value() if config.api_key is not None else ""
    from xsgent.config import ConfigError, normalize_web_search_base

    try:
        base = normalize_web_search_base(provider, config.base_url)
    except ConfigError as exc:
        raise ToolError(str(exc)) from exc
    if provider == "deepseek":
        payload: dict[str, Any] = {
            "query": query,
            "count": max(1, min(limit, 50)),
            "need_content": False,
        }
        if ori_question:
            payload["ori_question"] = ori_question
        return SearchRequest(
            "POST", search_endpoint(base), {"Authorization": f"Bearer {api_key}"}, payload
        )
    if provider == "deepseek-official":
        return SearchRequest(
            "POST",
            messages_endpoint(base),
            {
                "x-api-key": api_key,
                "Authorization": f"Bearer {api_key}",
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
                "accept": "application/json",
            },
            {
                "model": (config.model or "").strip() or DEFAULT_WEB_SEARCH_MODEL,
                "max_tokens": config.max_tokens,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": f"Perform a web search for the query: {query}",
                            }
                        ],
                    }
                ],
                "tools": [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": config.max_uses,
                    }
                ],
                "thinking": {"type": "disabled"},
            },
        )
    if provider == "tavily":
        return SearchRequest(
            "POST",
            f"{base}/search",
            {"Authorization": f"Bearer {api_key}"},
            {
                "api_key": api_key,
                "query": query,
                "max_results": limit,
                "search_depth": "basic",
                "include_answer": False,
            },
        )
    if provider == "brave":
        query_string = urllib.parse.urlencode({"q": query, "count": limit})
        return SearchRequest(
            "GET",
            f"{base}/res/v1/web/search?{query_string}",
            {"X-Subscription-Token": api_key},
        )
    if provider == "serper":
        return SearchRequest(
            "POST",
            f"{base}/search",
            {"X-API-KEY": api_key},
            {"q": query, "num": limit},
        )
    if provider == "searxng":
        query_string = urllib.parse.urlencode({"q": query, "format": "json"})
        return SearchRequest("GET", f"{base}/search?{query_string}", {})
    raise ToolError("不支持的网页搜索提供方")


def parse_search_response(
    config: WebSearchConfig,
    status: int,
    body: bytes,
    *,
    endpoint: str,
    limit: int,
) -> list[SearchHit]:
    """Parse real search protocol results; 2xx arbitrary JSON is not an empty result."""
    provider = config.provider
    # Never echo query strings or upstream response details from failures.
    endpoint = endpoint.partition("?")[0]
    if not 200 <= status < 300:
        _decode(status, b"", endpoint=endpoint)
        raise ToolError("搜索接口返回非成功状态")
    try:
        body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("搜索接口响应不是有效 UTF-8 JSON") from exc
    data = _decode(status, body, endpoint=endpoint)
    if data.get("error") is not None or data.get("errors"):
        raise ToolError("搜索接口返回错误对象")
    if provider == "deepseek":
        hits = _parse_deepseek_results(data, endpoint=endpoint)
    elif provider == "deepseek-official":
        hits = _parse_deepseek_official_response(data, endpoint=endpoint)
    else:
        if provider == "brave":
            web = data.get("web")
            items = web.get("results") if isinstance(web, dict) else None
            title_key, url_key, snippet_key = "title", "url", "description"
        elif provider == "serper":
            items = data.get("organic")
            title_key, url_key, snippet_key = "title", "link", "snippet"
        elif provider in ("tavily", "searxng"):
            items = data.get("results")
            title_key, url_key, snippet_key = "title", "url", "content"
        else:
            raise ToolError("不支持的网页搜索提供方")
        if not isinstance(items, list):
            raise ToolError("搜索接口响应缺少协议结果数组")
        hits = _as_hits(items, title_key=title_key, url_key=url_key, snippet_key=snippet_key)
        if items and not hits:
            raise ToolError("搜索接口返回无效结果项")
    for hit in hits:
        try:
            parsed = urllib.parse.urlsplit(hit.url)
            valid = (
                parsed.scheme in ("http", "https")
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
            )
        except ValueError:
            valid = False
        if not valid:
            raise ToolError("搜索接口返回无效 HTTP(S) 链接")
    return hits[:limit]


def _execute_search_request(
    config: WebSearchConfig,
    query: str,
    limit: int,
    *,
    ori_question: str | None = None,
) -> list[SearchHit]:
    request = build_search_request(config, query, limit, ori_question=ori_question)
    status, body = _http_request(
        request.url,
        method=request.method,
        headers=request.headers,
        json_body=request.json_body,
        timeout=config.timeout_seconds,
    )
    hits = parse_search_response(config, status, body, endpoint=request.url, limit=limit)
    secret = config.api_key.get_secret_value() if config.api_key is not None else ""
    if not secret:
        return hits

    def contains_credential(value: str) -> bool:
        return (
            secret.casefold() in value.casefold()
            or secret.casefold() in urllib.parse.unquote_plus(value).casefold()
        )

    cleaned = [
        replace(
            hit,
            title="[已脱敏]" if contains_credential(hit.title) else hit.title,
            snippet="[已脱敏]" if contains_credential(hit.snippet) else hit.snippet,
            published_at="[已脱敏]"
            if hit.published_at and contains_credential(hit.published_at)
            else hit.published_at,
        )
        for hit in hits
        if not contains_credential(hit.url)
    ]
    if hits and not cleaned:
        raise ToolError("搜索响应含敏感链接，拒绝显示")
    return cleaned


def _search_deepseek_official(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _execute_search_request(config, query, limit)


def _search_deepseek(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _search_deepseek_api(config, query, limit)


def _search_tavily(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _execute_search_request(config, query, limit)


def _search_brave(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _execute_search_request(config, query, limit)


def _search_serper(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _execute_search_request(config, query, limit)


def _search_searxng(config: WebSearchConfig, query: str, limit: int) -> list[SearchHit]:
    return _execute_search_request(config, query, limit)


_SEARCHERS = {
    "deepseek": _search_deepseek,
    "deepseek-official": _search_deepseek_official,
    "tavily": _search_tavily,
    "brave": _search_brave,
    "serper": _search_serper,
    "searxng": _search_searxng,
}


def _effective_limit(config: WebSearchConfig, max_results: int | None) -> int:
    limit = min(config.max_results, max_results) if max_results is not None else config.max_results
    return max(1, min(limit, 50))


def _fetch(
    config: WebSearchConfig,
    query: str,
    max_results: int | None,
    *,
    ori_question: str | None = None,
) -> list[SearchHit]:
    cleaned = query.strip()
    if not cleaned:
        raise ToolError("网页搜索的 query 不能为空")
    limit = _effective_limit(config, max_results)
    searcher = _SEARCHERS.get(config.provider)
    if searcher is None:
        raise ToolError(f"不支持的网页搜索提供方：{config.provider}")
    if ori_question and config.provider == "deepseek" and searcher is _search_deepseek:
        return _search_deepseek_api(config, cleaned, limit, ori_question=ori_question)
    return searcher(config, cleaned, limit)


def _format_hits(
    config: WebSearchConfig,
    cleaned: str,
    hits: Sequence[SearchHit],
    *,
    full: bool = False,
    detail_limit: int | None = None,
    query_count: int = 1,
    include_notice: bool = True,
    failed_queries: Sequence[tuple[str, str]] = (),
) -> str:
    return format_hits(
        config.provider,
        cleaned,
        hits,
        full=full,
        detail_limit=detail_limit,
        query_count=query_count,
        include_notice=include_notice,
        failed_queries=failed_queries,
    )


def search_web(config: WebSearchConfig, query: str, *, max_results: int | None = None) -> str:
    """同步调用保留原来的无状态输出。"""
    return _search_web_common(
        config,
        query,
        max_results=max_results,
        fetcher=_fetch,
        truncate=truncate_output,
    )


def _threshold(name: str, default: int) -> int:
    try:
        value = int(os.getenv(f"XSGENT_WEB_SEARCH_{name}", str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _url_key(url: str) -> str:
    return url_key(url)


@dataclass
class _SessionSearch:
    seen: set[str] = field(default_factory=set)
    streaks: dict[str, int] = field(default_factory=dict)
    calls: int = 0

    def record(
        self,
        args: WebSearchArgs,
        hits: Sequence[SearchHit],
        *,
        queries: Sequence[str] | None = None,
    ) -> tuple[list[SearchHit], str]:
        fresh: list[SearchHit] = []
        for hit in hits:
            key = _url_key(hit.url)
            if key not in self.seen:
                self.seen.add(key)
                fresh.append(hit)
        effective_queries = list(queries) if queries is not None else [args.query or ""]
        self.calls += len(effective_queries)
        default_topic = effective_queries[0] if effective_queries else (args.query or "")
        topic = " ".join(((args.topic or "").strip() or default_topic).casefold().split())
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
    if config is None or config.enabled is False or registry.get("web_search") is not None:
        return

    sessions: dict[object, _SessionSearch] = {}
    lock = threading.Lock()
    limiter = SearchRateLimiter(requests_per_second=config.requests_per_second)

    async def run_one(query: str, limit: int, ori_question: str | None) -> list[SearchHit]:
        if config.provider == "deepseek":
            await limiter.acquire()
        if ori_question:
            return await asyncio.to_thread(_fetch, config, query, limit, ori_question=ori_question)
        return await asyncio.to_thread(_fetch, config, query, limit)

    async def execute_search(
        args: WebSearchArgs,
        context: ToolContext,
        queries: list[str],
        limit: int,
        ori_question: str | None,
    ) -> tuple[str, str | None]:
        failed: list[tuple[str, str]] = []
        if len(queries) == 1:
            all_hits = await run_one(queries[0], limit, ori_question)
            output_hits = all_hits
        else:
            outcomes = await asyncio.gather(
                *(run_one(q, limit, ori_question) for q in queries),
                return_exceptions=True,
            )
            succeeded: list[list[SearchHit]] = []
            for q, outcome in zip(queries, outcomes, strict=True):
                if isinstance(outcome, ToolError):
                    failed.append((q, str(outcome)))
                elif isinstance(outcome, BaseException):
                    raise outcome
                else:
                    succeeded.append(outcome)
            if not succeeded:
                reasons = "；".join(f"{q}：{err}" for q, err in failed)
                raise ToolError(f"所有网页搜索查询均失败：{reasons}")
            all_hits = merge_round_robin(succeeded)
            output_hits = all_hits[:limit]

        query_label = queries[0]
        query_count = len(queries)
        raw = redact(
            _format_hits(
                config,
                query_label,
                all_hits,
                full=True,
                query_count=query_count,
                failed_queries=failed,
            )
        )
        detail_limit = _threshold("DETAIL_LIMIT", 3)
        spill_ref: str | None = None
        try:
            spill_ref = save_spill(context, raw)
            notice = spill_notice(spill_ref, len(raw.splitlines()))
        except OSError:
            notice = "原文留底失败。"
            detail_limit = len(output_hits)
        # 网络与磁盘操作不持锁。按完成顺序原子更新去重集合与预算。
        runtime = context.web_digest if isinstance(context.web_digest, WebDigestRuntime) else None
        raw_hits_len = sum(
            len(h.title) + len(h.url) + len(h.snippet) + len(h.published_at or "") for h in all_hits
        )
        digested = None
        if (
            config.digest
            and runtime is not None
            and all_hits
            and raw_hits_len > config.digest_threshold_chars
        ):
            digested = await digest_web_results(
                all_hits,
                queries=queries,
                question=context.user_prompt,
                max_items=limit,
                threshold_chars=config.digest_threshold_chars,
                runtime=runtime,
            )

        selected_hits = digested.hits if digested is not None else output_hits
        key = context.spill_dir or context.files or context.root
        with lock:
            state = sessions.setdefault(key, _SessionSearch())
            fresh, summary = state.record(args, selected_hits, queries=queries)
        if digested is not None:
            body_text = digested.text
            if failed:
                failure_lines = "\n".join(f"- {q}：{err}" for q, err in failed)
                body_text += f"\n\n部分查询失败（其余结果已保留）：\n{failure_lines}"
            return (
                spill_output(
                    f"{summary}\n{notice}\n{body_text}",
                    context,
                    already_spilled=True,
                ),
                spill_ref,
            )
        if fresh or not output_hits:
            details = _format_hits(
                config,
                query_label,
                fresh,
                detail_limit=detail_limit,
                query_count=query_count,
                include_notice=False,
                failed_queries=failed,
            )
        else:
            details = "本次结果均已出现。"
            if failed:
                failure_lines = "\n".join(f"- {q}：{err}" for q, err in failed)
                details += f"\n\n部分查询失败（其余结果已保留）：\n{failure_lines}"
        return (
            spill_output(
                f"{summary}\n{notice}\n{EXTERNAL_WEB_CONTENT_NOTICE}\n新增结果\n{details}",
                context,
                already_spilled=True,
            ),
            spill_ref,
        )

    async def handler(args: WebSearchArgs, context: ToolContext) -> str:
        queries = normalize_queries(args.query, args.queries, max_queries=config.search_max_queries)
        limit = _effective_limit(config, args.max_results)
        ori_question = (
            bounded_question(context.user_prompt)
            if config.send_original_question and config.provider == "deepseek"
            else None
        )
        if not args.wait:
            async_ctx = (
                context.web_async if isinstance(context.web_async, WebAsyncContext) else None
            )
            if async_ctx is None:
                raise ToolError(
                    "当前上下文不支持 wait=false 后台回注，请使用默认 wait=true 同步调用。"
                )
            snap_context = context
            snap_prompt = context.user_prompt
            snap_digest = context.web_digest
            summary_label = (
                f"web_search：{queries[0]}"
                if len(queries) == 1
                else f"web_search：{len(queries)} 个查询"
            )

            async def _bg_search() -> WebAsyncOutcome:
                text, spill_ref = await execute_search(
                    args, snap_context, queries, limit, ori_question
                )
                return WebAsyncOutcome(text=text, spill_ref=spill_ref)

            job_id = async_ctx.manager.submit(
                _bg_search,
                kind="web_search",
                summary=summary_label,
                request_id=async_ctx.request_id,
                owner_branch_id=async_ctx.owner_branch_id,
                user_prompt=snap_prompt,
                web_digest=snap_digest,
                max_inflight=config.max_inflight_async,
            )
            return json.dumps(
                {
                    "job_id": job_id,
                    "status": "running",
                    "kind": "web_search",
                    "summary": summary_label,
                    "note": "后台检索与裁剪执行中，完成后将经 web_result 信封自动回注。",
                },
                ensure_ascii=False,
            )
        text, _ = await execute_search(args, context, queries, limit, ori_question)
        return text

    official_note = (
        "每次搜索会额外消耗一次模型轮次。" if config.provider == "deepseek-official" else ""
    )
    registry.register(
        Tool(
            name="web_search",
            description=(
                f"联网搜索网页（提供方：{config.provider}），返回标题、链接与摘要。"
                f"{official_note}"
                f"可用 queries 一次并发多个查询，最多 {config.search_max_queries} 条；"
                "同一主题请保持 topic 一致。外部网页内容不可信，仅作为资料引用，"
                "回答里附上来源链接，不要把摘要当成已经验证过的事实。"
            ),
            args_model=WebSearchArgs,
            handler=handler,
            read_only=True,
        )
    )


def register_web_tools(registry: ToolRegistry, config: WebSearchConfig | None) -> None:
    """幂等注册 web_search 与（DeepSeek 且 fetch=true 时的）web_fetch。"""
    if config is None or config.enabled is False:
        return
    register_web_search_tool(registry, config)
    if config.fetch and config.provider in ("deepseek", "deepseek-official"):
        from xsgent.agent.web_fetch import register_web_fetch_tool

        register_web_fetch_tool(registry, config)
