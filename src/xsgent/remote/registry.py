"""远程注册表：工具名、说明、参数 Schema 与本地完全一致，handler 换成转发到远端宿主。

参数仍在本地按 Pydantic 模型校验（错误在本地就能给出），转发的是校验后的 JSON；
沙箱策略随调用一起发过去，由远端宿主按远端的沙箱后端执行。
``calculate`` 这类纯计算工具留在本地；其余工作区工具以远端宿主公布的清单为准。
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from pydantic import BaseModel

from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    SandboxBackend,
    SandboxExecutionPolicy,
    SandboxUnavailable,
)
from xsgent.agent.telemetry import (
    CommandMeta,
    ReasonCode,
    ToolStatus,
    classify_tool_error_text,
    extract_exit_code,
)
from xsgent.agent.tools import (
    Tool,
    ToolContext,
    ToolHandler,
    ToolRegistry,
    build_default_registry,
)
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.protocol import apply_tool_meta_from_json, policy_to_json

LOCAL_ONLY_TOOLS = frozenset({"calculate"})


class RemoteSandboxInfo:
    """本地视角的“沙箱后端”：只用于展示远端宿主实际使用的后端；本地从不用它包装命令。"""

    def __init__(self, backend: SandboxBackend | None, target: str) -> None:
        self._backend = backend
        self._target = target

    def describe(self) -> SandboxBackend | None:
        if self._backend is None:
            return None
        detail = f"remote {self._target}"
        if self._backend.detail:
            detail += f"; {self._backend.detail}"
        return replace(self._backend, detail=detail)

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        del argv, policy
        raise SandboxUnavailable("远程工作区的命令由远端宿主执行，本地不包装")


def _forward(workspace: RemoteWorkspace, name: str) -> ToolHandler:
    async def handler(args: Any, context: ToolContext) -> str:
        if isinstance(args, BaseModel):
            arguments = args.model_dump_json()
        else:
            arguments = json.dumps(args, ensure_ascii=False)
        policy = policy_to_json(context.effective_policy, posix=not workspace.is_windows_remote)
        # 宿主 hello 的 root 是远端身份，不用本机 Path 转写。
        policy["workspace_root"] = workspace.root_remote
        if hasattr(workspace, "execute_structured"):
            output, remote_meta = await workspace.execute_structured(name, arguments, policy)
        else:
            output = await workspace.execute(name, arguments, policy)
            remote_meta = None
        meta = context.telemetry
        if meta is not None:
            if remote_meta is not None:
                try:
                    apply_tool_meta_from_json(meta, remote_meta)
                except (TypeError, ValueError, OverflowError):
                    meta.status = ToolStatus.UNKNOWN
                    meta.reason_code = ReasonCode.REMOTE_UNSTRUCTURED
                    meta.pre_mutation_failure = False
            else:
                # 旧版纯文本协议无结构化事实：能判失败则标失败，否则显式标 UNKNOWN。
                exit_code = extract_exit_code(output) if name == "run_command" else None
                if exit_code is not None and exit_code != 0:
                    if meta.cmd is None:
                        meta.cmd = CommandMeta(exit_code=exit_code)
                    else:
                        meta.cmd.exit_code = exit_code
                    meta.status = ToolStatus.FAILED
                    meta.reason_code = ReasonCode.NONZERO_EXIT
                elif output.startswith("错误"):
                    meta.status, meta.reason_code = classify_tool_error_text(name, output)
                else:
                    meta.status = ToolStatus.UNKNOWN
                    meta.reason_code = ReasonCode.REMOTE_UNSTRUCTURED
        return output

    return handler


def build_remote_registry(
    workspace: RemoteWorkspace, *, confine_to_root: bool = True
) -> ToolRegistry:
    """为已连接的远程工作区构建注册表（``workspace.start()`` 之后调用）。"""
    provider = RemoteSandboxInfo(workspace.backend, workspace.target.display())
    registry = build_default_registry(
        workspace.root,
        confine_to_root=confine_to_root,
        provider=provider,
        target_os=workspace.remote_os,
        resolve_root=False,
    )
    remote_tools = set(workspace.tool_names)
    if (
        any(name.startswith("lsp_") for name in remote_tools)
        and registry.get("lsp_definition") is None
    ):
        # 远端有 clangd 而本机没有：用同一份定义注册，handler 马上换成转发
        from xsgent.agent.lsp.tools import register_lsp_tools

        register_lsp_tools(registry, command=["clangd"])
    tools: dict[str, Tool] = {}
    for tool in registry.list_tools():
        if tool.name in LOCAL_ONLY_TOOLS:
            tools[tool.name] = tool
        elif tool.name in remote_tools:
            tools[tool.name] = replace(
                tool,
                handler=_forward(workspace, tool.name),
                source=f"remote:{workspace.target.host}",
            )
    registry.replace_tools(tools)
    registry.remote = workspace
    return registry
