"""内置无头浏览器 MCP 插件（封装 @playwright/mcp）。

按设计 0005 扩展体系接入无头浏览器能力：
- 默认通过 stdio 启动 `npx -y @playwright/mcp@latest --headless`（支持自定义命令与浏览器引擎）。
- 只读导航、Accessibility Snapshot、控制台/网络日志查询免审批；
  点击、填表、执行脚本、文件上传等变更操作受审批门控。
"""

from __future__ import annotations

import os
import shutil

from xsgent.config import (
    DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_MCP_TOOL_TIMEOUT_SECONDS,
    McpServerConfig,
)
from xsgent.extensions.api import PluginContext, PluginContribution, PluginError

READONLY_BROWSER_TOOLS: frozenset[str] = frozenset(
    {
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_take_screenshot",
        "browser_console_messages",
        "browser_network_requests",
        "browser_tab_list",
        "browser_wait_for",
    }
)

_BROWSER_INSTRUCTIONS = (
    "无头浏览器 MCP（Playwright）使用规范：\n"
    "1. 优先使用 `browser_snapshot`（可访问性树）定位元素与断言文本，"
    "仅在排查视觉样式时再截图，避免浪费上下文。\n"
    "2. 前端回归排查请同时检查 `browser_console_messages` 与 `browser_network_requests`。\n"
    "3. 涉及点击提交、表单填写、脚本执行的操作会自动进入审批流程，请说明操作目标。"
)


def _resolve_browser_command(command: str, *, is_windows: bool | None = None) -> str:
    """在 Windows 上将 npx 等批处理命令解析为可执行完整路径（如 npx.cmd）。"""
    win = (os.name == "nt") if is_windows is None else is_windows
    if not win:
        return command
    resolved = shutil.which(command)
    if resolved:
        return resolved
    if command.casefold() == "npx":
        resolved_cmd = shutil.which("npx.cmd")
        if resolved_cmd:
            return resolved_cmd
        return "npx.cmd"
    return command


class BrowserPlugin:
    """基于 @playwright/mcp 的受控无头浏览器内置插件。"""

    name = "browser"
    version = "0.1.0"
    description = "无头浏览器 MCP（@playwright/mcp）：页面导航、可访问性快照与前端控制台诊断"

    def activate(self, ctx: PluginContext) -> PluginContribution:
        raw_command = str(ctx.option("command", str, "npx") or "npx")
        command = _resolve_browser_command(raw_command)
        headless = bool(ctx.option("headless", bool, True))
        browser = str(ctx.option("browser", str, "chromium") or "chromium").strip() or "chromium"
        auto_approve_reads = bool(ctx.option("auto_approve_reads", bool, True))
        raw_startup = ctx.option(
            "startup_timeout_seconds", float, DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
        )
        startup = (
            float(raw_startup)
            if isinstance(raw_startup, (int, float)) and raw_startup > 0
            else float(DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS)
        )
        raw_tool_timeout = ctx.option(
            "tool_timeout_seconds", float, DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
        )
        tool_timeout = (
            float(raw_tool_timeout)
            if isinstance(raw_tool_timeout, (int, float)) and raw_tool_timeout > 0
            else float(DEFAULT_MCP_TOOL_TIMEOUT_SECONDS)
        )

        raw_args = ctx.options.get("args")
        if isinstance(raw_args, list) and all(isinstance(x, str) for x in raw_args):
            args = tuple(raw_args)
        else:
            built = ["-y", "@playwright/mcp@latest", "--browser", browser]
            if headless:
                built.append("--headless")
            args = tuple(built)

        trusted = tuple(sorted(READONLY_BROWSER_TOOLS)) if auto_approve_reads else ()
        try:
            server = McpServerConfig(
                name="playwright",
                command=command,
                args=args,
                trusted_tools=trusted,
                read_only_tools=tuple(sorted(READONLY_BROWSER_TOOLS)),
                instructions=_BROWSER_INSTRUCTIONS,
                startup_timeout_seconds=startup,
                tool_timeout_seconds=tool_timeout,
            )
        except ValueError as exc:
            raise PluginError(str(exc)) from exc

        summary = (
            f"命令：{command} {' '.join(args)}",
            "只读免审批：" + ("开启" if auto_approve_reads else "关闭"),
        )
        return PluginContribution(mcp_servers=(server,), summary=summary)
