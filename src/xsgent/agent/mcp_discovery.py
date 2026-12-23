"""只向模型公布大 MCP 目录的检索与调用入口，执行仍走原工具的审批链。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry
from xsgent.llm import ToolCall

SEARCH = "mcp_search_tools"
CALL = "mcp_call_tool"
DIRECT_LIMIT = 5


class SearchArgs(BaseModel):
    query: str = Field(default="", description="按名称、服务器或描述检索，留空浏览全部")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=3, ge=1, le=5)


class CallArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="搜索结果中的完整工具名")
    arguments: dict[str, Any] = Field(description="符合工具 parameters 的 JSON 对象")


async def _invalid_call(args: CallArgs, context: ToolContext) -> str:
    raise ToolError("当前会话没有该 MCP 工具，请用 mcp_search_tools 查询完整名称")


def discovery_registry(registry: ToolRegistry) -> ToolRegistry:
    catalog = [t for t in registry.list_tools() if t.source.startswith("mcp:")]
    if len(catalog) <= DIRECT_LIMIT or registry.get(SEARCH) or registry.get(CALL):
        return registry
    servers = ", ".join(sorted({t.source[4:] for t in catalog}))

    async def search(args: SearchArgs, context: ToolContext) -> str:
        words = args.query.casefold().split()
        matches = [
            t
            for t in catalog
            if all(w in f"{t.name} {t.source} {t.description}".casefold() for w in words)
        ]
        matches.sort(key=lambda t: (args.query.casefold() not in t.name.casefold(), t.name))
        page = matches[args.offset : args.offset + args.limit]
        end = args.offset + len(page)
        return json.dumps(
            {
                "total": len(matches),
                "next_offset": end if end < len(matches) else None,
                "tools": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters_schema(),
                        "requires_approval": t.requires_approval,
                    }
                    for t in page
                ],
            },
            ensure_ascii=False,
        )

    return registry.fork(
        include=lambda t: not t.source.startswith("mcp:"),
        extra=(
            Tool(
                SEARCH,
                f"检索 MCP 工具定义，再用 {CALL} 调用。可用服务器：{servers}",
                SearchArgs,
                search,
                read_only=True,
            ),
            Tool(
                CALL,
                "按完整名称和参数调用已检索的 MCP 工具，沿用原工具权限。",
                CallArgs,
                _invalid_call,
            ),
        ),
    )


def resolve_mcp_call(registry: ToolRegistry, call: ToolCall) -> ToolCall:
    if call.name != CALL:
        return call
    try:
        args = CallArgs.model_validate_json(call.arguments)
    except ValidationError:
        return call
    target = registry.get(args.name)
    if target is None or not target.source.startswith("mcp:"):
        return call
    return replace(call, name=target.name, arguments=json.dumps(args.arguments, ensure_ascii=False))
