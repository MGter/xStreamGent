"""只向模型公布大 MCP 目录的检索与调用入口，执行仍走原工具的审批链。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry
from xsgent.llm import ToolCall

SEARCH = "mcp_search_tools"
CALL = "mcp_call_tool"
DIRECT_LIMIT = 5
# 开启 defer_builtin 时默认延迟暴露的低频内置工具（仍可通过搜索/调用或直呼执行）
DEFERRED_BUILTIN_TOOLS: frozenset[str] = frozenset(
    {
        "ssh_exec",
        "data_analyze",
        "calculate",
        "outline",
        "read_symbol",
        "find_symbol",
        "command_output",
        "command_kill",
    }
)
# 低频工程工具按组试验延迟暴露（未选中的组保持直接暴露作为对照）
ToolExposureProfile = str  # "full" | "compact"

DEFERRED_TOOL_GROUPS: dict[str, frozenset[str]] = {
    "symbols": frozenset({"outline", "read_symbol", "find_symbol"}),
    "analysis": frozenset({"calculate", "data_analyze"}),
    "remote": frozenset({"ssh_exec"}),
    "background": frozenset({"command_output", "command_kill"}),
    "lsp": frozenset({"lsp_definition", "lsp_references", "lsp_hover", "lsp_rename"}),
    # Only real ToolRegistry entries; branch/worktree/queue controls remain visible.
    "toolchain": frozenset(
        {
            "diagnose",
            "checkpoint_create",
            "mutation_test",
            "property_test",
            "speculate_hypotheses",
            "record_replay",
            "git_rerere_reuse",
            "metrics_report",
            "git_bisect_locate",
            "delta_debug",
            "differential_test",
            "failure_replay",
        }
    ),
}

COMPACT_DEFERRED_BUILTIN_TOOLS: frozenset[str] = frozenset().union(*DEFERRED_TOOL_GROUPS.values())


def get_deferred_builtin_tools(profile: ToolExposureProfile = "full") -> frozenset[str]:
    """按工具曝光档位返回需延迟暴露的内置工具集合（设计 0043 A03）。"""
    if str(profile or "").strip().lower() == "compact":
        return COMPACT_DEFERRED_BUILTIN_TOOLS
    return DEFERRED_BUILTIN_TOOLS


COMPACT_DESC_CHARS = 160


class SearchArgs(BaseModel):
    query: str = Field(default="", description="按名称、服务器或描述关键词检索，留空浏览全部")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=3, ge=1, le=5)
    include_schema: bool = Field(
        default=False,
        description="多条结果时是否内嵌完整 parameters schema（默认精简以节省上下文）",
    )


def _compact_description(text: str) -> str:
    single = " ".join(text.split())
    if len(single) <= COMPACT_DESC_CHARS:
        return single
    return single[: COMPACT_DESC_CHARS - 1].rstrip() + "…"


def _format_tool_entry(tool: Tool, *, full: bool) -> dict[str, Any]:
    if full:
        return {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters_schema(),
            "requires_approval": tool.requires_approval,
        }
    schema = tool.parameters_schema()
    props = schema.get("properties") if isinstance(schema, dict) else None
    required = schema.get("required") if isinstance(schema, dict) else None
    entry: dict[str, Any] = {
        "name": tool.name,
        "description": _compact_description(tool.description),
        "requires_approval": tool.requires_approval,
    }
    if isinstance(props, dict) and props:
        entry["parameter_names"] = list(props)
    if isinstance(required, list) and required:
        entry["required"] = required
    return entry


class CallArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="搜索结果中的完整工具名")
    arguments: dict[str, Any] = Field(description="符合工具 parameters 的 JSON 对象")


async def _invalid_call(args: CallArgs, context: ToolContext) -> str:
    raise ToolError("当前会话没有该按需工具，请用 mcp_search_tools 查询完整名称")


def discovery_registry(
    registry: ToolRegistry,
    *,
    defer_builtin: bool = False,
    defer_groups: Sequence[str] | None = None,
    experiment_metrics: bool = False,
    profile: ToolExposureProfile = "full",
) -> ToolRegistry:
    """按需暴露低频工具：核心工具常驻；可按组试验延迟暴露并记录发现指标。

    ``defer_groups`` 为 None 时沿用旧策略：``defer_builtin=True`` 延迟全部低频内置工具；
    显式传入组名时只延迟这些组，其余组保持直接暴露作为对照组。
    """
    mcp_catalog = [t for t in registry.list_tools() if t.source.startswith("mcp:")]
    defer_mcp = len(mcp_catalog) > DIRECT_LIMIT
    if defer_groups is not None:
        selected: set[str] = set()
        for group in defer_groups:
            selected.update(DEFERRED_TOOL_GROUPS.get(str(group), ()))
        deferred_builtin_names = frozenset(selected)
    elif defer_builtin:
        deferred_builtin_names = get_deferred_builtin_tools(profile)
    else:
        deferred_builtin_names = frozenset()
    builtin_catalog = [t for t in registry.list_tools() if t.name in deferred_builtin_names]
    catalog = (mcp_catalog if defer_mcp else []) + builtin_catalog
    if not catalog or registry.get(SEARCH) or registry.get(CALL):
        return registry
    deferred_names = {t.name for t in catalog}
    hints: list[str] = []
    if builtin_catalog:
        hints.append("内置：" + ", ".join(sorted(t.name for t in builtin_catalog)))
    if defer_mcp:
        servers = ", ".join(sorted({t.source[4:] for t in mcp_catalog}))
        hints.append("MCP：" + servers)
    scope_desc = "；".join(hints)

    async def search(args: SearchArgs, context: ToolContext) -> str:
        phrase = args.query.strip().casefold()
        words = list(dict.fromkeys(phrase.split()))
        scored: list[tuple[tuple[Any, ...], int, Tool]] = []
        for order, tool in enumerate(catalog):
            name_cf = tool.name.casefold()
            haystack = f"{name_cf} {tool.source.casefold()} {tool.description.casefold()}"
            if not words:
                scored.append(((0, 0, 0, 0, "", order), order, tool))
                continue
            hits = sum(1 for w in words if w in haystack)
            if hits == 0:
                continue
            name_hits = sum(1 for w in words if w in name_cf)
            key = (
                phrase not in name_cf,
                hits != len(words),
                -name_hits,
                -hits,
                phrase not in haystack,
                name_cf,
                order,
            )
            scored.append((key, order, tool))
        scored.sort(key=lambda item: (item[0], item[1]))
        matches = [tool for _, _, tool in scored]
        page = matches[args.offset : args.offset + args.limit]
        if context.telemetry is not None:
            discovery_payload: dict[str, Any] = {
                "action": "search",
                "query": args.query,
                "total_matches": len(matches),
                "returned": len(page),
                "deferred_builtin_hits": sum(1 for t in page if t.name in deferred_builtin_names),
            }
            if experiment_metrics:
                discovery_payload.update(
                    {
                        "first_input_chars": len(args.query),
                        "hit_rate": round(len(matches) / max(1, len(catalog)), 4),
                        "extra_roundtrip": True,
                        "fallback": None if matches else "original_exposure",
                    }
                )
            context.telemetry.discovery = discovery_payload
        end = args.offset + len(page)
        full_all = args.include_schema or len(page) == 1
        tools_payload = [
            _format_tool_entry(
                tool,
                full=full_all or (bool(phrase) and phrase == tool.name.casefold()),
            )
            for tool in page
        ]
        result: dict[str, Any] = {
            "total": len(matches),
            "next_offset": end if end < len(matches) else None,
            "tools": tools_payload,
        }
        if experiment_metrics and not matches:
            result["fallback"] = "original_exposure"
        if not full_all and len(page) > 1:
            result["hint"] = (
                "以上为精简目录；精确查单个工具名或传 include_schema=true 获取完整参数 schema"
            )
        from xsgent.agent.trace_audit import append_global_trace

        append_global_trace(
            "mcp/discovery",
            action="search",
            query=str(args.query or "")[:120],
            found_count=len(result.get("tools") or ()),
            ok=True,
        )
        return json.dumps(result, ensure_ascii=False)

    return registry.fork(
        include=lambda t: t.name not in deferred_names,
        extra=(
            Tool(
                SEARCH,
                f"检索按需工具定义，再用 {CALL} 调用。可用（{scope_desc}）",
                SearchArgs,
                search,
                read_only=True,
            ),
            Tool(
                CALL,
                "按完整名称和参数调用已检索的按需工具（内置扩展或 MCP），沿用原工具权限。",
                CallArgs,
                _invalid_call,
            ),
        ),
    )


def resolve_mcp_call_with_meta(
    registry: ToolRegistry, call: ToolCall, *, visible_registry: ToolRegistry | None = None
) -> tuple[ToolCall, dict[str, Any] | None]:
    if call.name != CALL:
        return call, None
    try:
        args = CallArgs.model_validate_json(call.arguments)
    except ValidationError:
        return call, None
    target = registry.get(args.name)
    if target is None or not (
        target.source.startswith("mcp:") or target.name in COMPACT_DEFERRED_BUILTIN_TOOLS
    ):
        return call, None
    if visible_registry is not None and visible_registry.get(target.name) is not None:
        return call, None
    discovery = {
        "action": "call",
        "target_tool": args.name,
        "target_source": target.source,
        "is_deferred_builtin": args.name in COMPACT_DEFERRED_BUILTIN_TOOLS,
    }
    from xsgent.agent.trace_audit import append_global_trace

    append_global_trace(
        "mcp/discovery",
        action="call",
        target_tool=args.name,
        target_source=target.source,
        ok=True,
    )
    resolved = replace(
        call, name=target.name, arguments=json.dumps(args.arguments, ensure_ascii=False)
    )
    return resolved, discovery


def resolve_mcp_call(registry: ToolRegistry, call: ToolCall) -> ToolCall:
    resolved, _ = resolve_mcp_call_with_meta(registry, call)
    return resolved
