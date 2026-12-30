"""Web audit 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
from typing import Any, cast

from xsgent.app.audit import diff_context_snapshots
from xsgent.app.view.usage_overview import build_usage_overview
from xsgent.logs import get_logger
from xsgent.web.hub_types import (
    Client,
    HubError,
    text_arg,
)
from xsgent.web.protocol import (
    AuditContextDiffRequest,
    MetricsRequest,
    OpRouter,
    UsageOverviewRequest,
    wire_args,
)
from xsgent.web.read_cache import ReadCacheBusy, SingleflightCache, sessions_dir_fingerprint

_log = get_logger(__name__)


async def handle_audit_context_diff(hub: Any, client: Client, req: AuditContextDiffRequest) -> Any:
    """按 prompt_hash / tools_hash 对比两次上下文原文快照差异（供审计面板按需展开）。"""
    args = wire_args(req)
    del client
    kind = text_arg(args, "kind", "prompt").strip().lower()
    if kind not in ("prompt", "tools"):
        raise HubError(f"不支持的快照对比类型：{kind}")
    from_hash = (text_arg(args, "fromHash") or text_arg(args, "from_hash")).strip()
    to_hash = (text_arg(args, "toHash") or text_arg(args, "to_hash")).strip()
    return await asyncio.to_thread(
        diff_context_snapshots,
        cast("Any", kind),
        from_hash,
        to_hash,
    )


async def handle_metrics(hub: Any, client: Client, req: MetricsRequest) -> Any:
    """返回当前会话的完整可视化统计快照（用量、tok/s、缓存、上下文构成与工具）。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    if args.get("includeContext"):
        prompt, schemas = await asyncio.to_thread(hub.compute_context_inputs, view)
        return hub.metrics_payload(view, system_prompt=prompt, tool_schemas=schemas)
    return hub.metrics_payload(view)


async def handle_usage_overview(hub: Any, client: Client, req: UsageOverviewRequest) -> Any:
    """返回本机跨会话用量总览（待机卡片：KPI、贡献热力图、世界经典书籍换算、模型与项目排行）。"""
    args = wire_args(req)
    del client
    workspace = text_arg(args, "workspace", "")
    current_workspace = text_arg(args, "currentWorkspace", "")
    raw_include_archived = args.get("includeArchived", True)
    if not isinstance(raw_include_archived, bool):
        raise HubError("参数 includeArchived 必须是布尔值")
    raw_days = args.get("days")
    days: int | None
    if raw_days is None or raw_days == "":
        days = None
    elif isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days not in (7, 30):
        raise HubError("参数 days 仅支持 7、30 或 null")
    else:
        days = raw_days
    cache = getattr(hub, "read_cache", None)
    if not isinstance(cache, SingleflightCache):
        cache = SingleflightCache(max_entries=64)
        hub.read_cache = cache
    force_refresh = bool(args.get("refresh"))
    fp = sessions_dir_fingerprint(hub.store.directory)
    cache_key = (
        f"usage:overview:{workspace}:{current_workspace}:"
        f"{int(raw_include_archived)}:{days}:{hub.settings.user_name}"
    )

    async def _compute_overview() -> dict[str, Any]:
        result = await asyncio.to_thread(
            build_usage_overview,
            hub.store,
            settings=hub.settings,
            workspace=workspace or None,
            include_archived=raw_include_archived,
            days=days,
            current_workspace=current_workspace or None,
        )
        result["userName"] = hub.settings.user_name
        return result

    try:
        return await cache.get_or_compute(
            cache_key,
            fp,
            _compute_overview,
            force_refresh=force_refresh,
        )
    except ReadCacheBusy as exc:
        raise HubError(str(exc)) from exc


def register(router: OpRouter) -> None:
    router.register("audit.context_diff", AuditContextDiffRequest, None, handle_audit_context_diff)
    router.register("metrics", MetricsRequest, None, handle_metrics)
    router.register("usage.overview", UsageOverviewRequest, None, handle_usage_overview)
