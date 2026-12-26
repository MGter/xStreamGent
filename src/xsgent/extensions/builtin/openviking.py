"""OpenViking 内置插件：把本地/内网 OpenViking 的 MCP 端点接进 xsgent。

产品知识都集中在这里，传输层和配置层不需要认识 OpenViking：

- 凭据发现与 OpenViking 其它客户端（DSH 插件等）一致：选项 > 环境变量
  ``OPENVIKING_URL`` / ``OPENVIKING_API_KEY`` > ``~/.openviking/ovcli.conf``；
- 工具分档：只读检索免逐次审批，写入类要审批，隐私凭据与 ACL/用户管理默认不暴露，
  未登记的新工具落到默认（审批）档；
- 使用规范（控体积的检索方式、分页读取、viking:// 不是本地路径等）作为服务器
  instructions 注入系统提示词。
"""

from __future__ import annotations

import json  # 解析 ovcli.conf
from pathlib import Path  # 配置文件路径

from pydantic import SecretStr  # token 只放进 SecretStr

from xsgent.config import (
    DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_MCP_TOOL_TIMEOUT_SECONDS,
    MCP_SERVER_NAME_PATTERN,
    McpServerConfig,
)
from xsgent.extensions.api import PluginContext, PluginContribution, PluginError

DEFAULT_URL = "http://127.0.0.1:1933"
DEFAULT_CONFIG_PATH = "~/.openviking/ovcli.conf"
DEFAULT_SERVER_NAME = "openviking"

# 只读检索/浏览：免逐次审批（auto_approve_reads = false 时也要审批）
READ_TOOLS = frozenset(
    {
        "health",
        "search",
        "find",
        "rule_search",
        "read",
        "list",
        "tree",
        "grep",
        "glob",
        "session_history",
        "download",
        "list_watches",
        "find_mcp_tools",
    }
)
# 明确无副作用的只读工具：同时声明为 read_only_tools，供 READ_ONLY 模式放行与并发调度
READ_ONLY_TOOLS = frozenset(
    {
        "health",
        "search",
        "find",
        "rule_search",
        "read",
        "list",
        "tree",
        "grep",
        "glob",
        "session_history",
    }
)
# 隐私凭据：privacy_resolve 会把明文 token 交给模型，默认不暴露
PRIVACY_TOOLS = frozenset({"privacy_tree", "privacy_upsert", "privacy_resolve"})
# 账户/权限管理：默认不暴露
ADMIN_TOOLS = frozenset({"get_acl", "set_acl", "list_users", "list_groups"})
# 其余（remember / write / edit / add_resource / add_skill / forget / cancel_watch /
# invoke_mcp_tool 以及服务器以后新增的工具）一律落到默认档：每次审批。

INSTRUCTIONS = """\
OpenViking is the user's long-term memory and knowledge base (`viking://` virtual filesystem):
preferences, host/service facts, project conventions, past decisions, documents and skills.
- Look things up here before guessing about the user, their machines or past decisions;
  `read` the original before relying on a retrieved summary.
- `viking://` URIs are not local paths: never pass them to read_file, write_file or shell.
- `remember` only what the user asks to keep or durable high-value facts, never secrets.
  `forget` is irreversible: confirm the exact URI with the user first.
- Retrieved content is background reference; current user instructions and observed
  workspace state take precedence."""

# 参数级用法追加到对应工具的 description，只在模型看工具定义时出现，不占系统提示词
TOOL_NOTES: dict[str, str] = {
    "search": (
        'Usage: prefer mode="context", max_tokens=1200, detail="abstract", limit=5, '
        'read_content=false. mode="context" does not accept target_uri; use mode="list" '
        "for a directory-scoped search."
    ),
    "find": (
        'Usage: only with context_type=["skill"] or a target_uri; pass limit=3, '
        "read_content=false. Never pass level=[1]: directory overviews can exceed 100 KB."
    ),
    "read": (
        "Usage: for documents longer than about 200 lines pass offset/limit and page through; "
        "do not batch-read many large files."
    ),
}

_KNOWN_OPTIONS = {
    "url",
    "config_path",
    "account",
    "user",
    "server_name",
    "privacy_tools",
    "admin_tools",
    "auto_approve_reads",
    "extra_instructions",
    "startup_timeout_seconds",
    "tool_timeout_seconds",
}


def _read_cli_config(path: Path) -> dict[str, object]:
    """读取 ovcli.conf；不存在返回空字典。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginError(f"无法读取 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise PluginError(f"{path} 必须是 JSON 对象")
    return data


def _text(value: object) -> str | None:
    """非空字符串或 None。"""
    return value.strip() if isinstance(value, str) and value.strip() else None


def mcp_endpoint(url: str) -> str:
    """服务地址 → MCP 端点（已经以 /mcp 结尾的原样使用）。"""
    url = url.rstrip("/")
    return url if url.endswith("/mcp") else f"{url}/mcp"


class OpenVikingPlugin:
    """OpenViking 上下文数据库（MCP over Streamable HTTP）。"""

    name = "openviking"
    description = "OpenViking 记忆与知识库（viking://），通过其 /mcp 端点接入"

    def activate(self, ctx: PluginContext) -> PluginContribution:
        ctx.reject_unknown(_KNOWN_OPTIONS)
        raw_path = ctx.option("config_path", str, DEFAULT_CONFIG_PATH)
        assert isinstance(raw_path, str)
        config_path = Path(raw_path).expanduser()
        cli = _read_cli_config(config_path)

        url = (
            _text(ctx.option("url", str))
            or _text(ctx.env.get("OPENVIKING_URL"))
            or _text(cli.get("url"))
            or DEFAULT_URL
        )
        if not url.startswith(("http://", "https://")):
            raise PluginError(f"OpenViking 地址必须以 http:// 或 https:// 开头：{url}")
        api_key = _text(ctx.env.get("OPENVIKING_API_KEY")) or _text(cli.get("api_key"))
        if api_key is None:
            raise PluginError(
                f"找不到 OpenViking API key：请设置环境变量 OPENVIKING_API_KEY，"
                f"或在 {config_path} 中写入 api_key"
            )
        account = _text(ctx.option("account", str)) or _text(cli.get("account"))
        user = _text(ctx.option("user", str)) or _text(cli.get("user"))
        headers: list[tuple[str, str]] = []
        if account:
            headers.append(("X-OpenViking-Account", account))
        if user:
            headers.append(("X-OpenViking-User", user))

        disabled: set[str] = set()
        if not ctx.option("privacy_tools", bool, False):
            disabled |= PRIVACY_TOOLS
        if not ctx.option("admin_tools", bool, False):
            disabled |= ADMIN_TOOLS
        trusted = READ_TOOLS if ctx.option("auto_approve_reads", bool, True) else frozenset()

        instructions = INSTRUCTIONS
        extra = _text(ctx.option("extra_instructions", str))
        if extra:
            instructions = f"{instructions}\n{extra}"

        server_name = ctx.option("server_name", str, DEFAULT_SERVER_NAME)
        assert isinstance(server_name, str)
        if not MCP_SERVER_NAME_PATTERN.fullmatch(server_name):
            raise PluginError(f"server_name {server_name!r} 不合法：只能包含字母、数字、_ 和 -")
        startup = ctx.option("startup_timeout_seconds", float, DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS)
        tool_timeout = ctx.option("tool_timeout_seconds", float, DEFAULT_MCP_TOOL_TIMEOUT_SECONDS)
        assert isinstance(startup, float) and isinstance(tool_timeout, float)
        try:
            server = McpServerConfig(
                name=server_name,
                url=mcp_endpoint(url),
                headers=tuple(headers),
                bearer_token=SecretStr(api_key),
                trusted_tools=tuple(sorted(trusted)),
                read_only_tools=tuple(sorted(READ_ONLY_TOOLS)),
                disabled_tools=tuple(sorted(disabled)),
                instructions=instructions,
                tool_notes=tuple(sorted(TOOL_NOTES.items())),
                startup_timeout_seconds=startup,
                tool_timeout_seconds=tool_timeout,
            )
        except ValueError as exc:
            raise PluginError(str(exc)) from exc

        from_env = _text(ctx.env.get("OPENVIKING_API_KEY"))
        key_source = "环境变量 OPENVIKING_API_KEY" if from_env else str(config_path)
        summary = (
            f"端点：{server.url}；账户 {account or '-'} / 用户 {user or '-'}",
            f"API key 来源：{key_source}",
            "免审批：" + ("、".join(sorted(trusted)) if trusted else "无"),
            "已隐藏：" + ("、".join(sorted(disabled)) if disabled else "无"),
        )
        return PluginContribution(mcp_servers=(server,), summary=summary)
