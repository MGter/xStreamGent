"""一次性子代理（subagent）：参数模型、容量池与系统提示词说明。

S0 只做一次性委派：父会话把独立子任务交给一个全新上下文的子会话，子会话用同一个
Agent 循环跑完，只把最终文本作为工具结果回传父会话。子会话有自己的 JSONL 会话文件
（meta 带 parent_id / root_id / depth / label），权限只继承父级快照、不能更宽，工具集
与父级相同但达到深度上限时不再提供 subagent；审批请求带来源标签冒泡到父级应答者。

同一棵委派树共享一个 SubagentManager：它管深度上限、同时活跃数和标签序号。
容量满时直接拒绝、不排队（排队会让父等子、子等名额，也会掩盖成本）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, field_validator

from xsgent.agent.orchestration import TaskSpec, swarm_start_schema
from xsgent.config import (
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    normalize_model_name,
    normalize_reasoning_effort,
)

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionToolParam

# 面向模型的工具名
SUBAGENT_TOOL_NAME = "subagent"
# 工具描述（发给模型，决定它什么时候委派）
SUBAGENT_TOOL_DESCRIPTION = (
    "Delegate a self-contained task to a subagent with a fresh context. Call multiple "
    "`subagent` calls in the same reply to investigate hosts, logs, hypotheses or code "
    "areas in parallel, run specialist triage, or edit disjoint `write_scopes` with "
    'isolation="worktree". Always set `role` when a listed expert matches. Give complete '
    "instructions with acceptance checks. Inherits current permissions; external MCP tools "
    "are opt-in via mcp_servers; returns only the final answer (no user prompts)."
)
# 可委派时追加到系统提示词里的说明
SUBAGENT_SYSTEM_NOTE = """
# Autonomous task orchestration
- Honor user constraints (plan-only, solo, read-only). In swarm mode follow the board
  instructions. Otherwise decide autonomously whether to work directly, batch `subagent`
  calls in one reply, or call `swarm_start` for sustained coordination.
- Default to planning and parallel delegation when triggered:
  * 3+ steps, 2+ modules/hosts/logs, or mixed investigate/edit/verify: write waves in
    `todo_write` alongside your first wave of read-only tool/subagent calls in the same
    reply (Wave 1 read-only evidence → Wave 2 edits/verification); avoid standalone
    `todo_write`-only turns.
  * 2+ independent hosts, log sources, hypotheses or code areas: dispatch multiple
    `subagent` calls together in ONE reply instead of probing serially in this context.
  * Specialist work (Linux/SSH/network/kernel, C++/ELF/gdb, FFmpeg/PCAP/TS, read-only
    trace/review, independent verification): delegate with the matching expert `role`.
  * 2+ disjoint file groups to edit: dispatch parallel writers with non-overlapping
    `write_scopes` and `isolation="worktree"`. Serialize overlapping edits.
  * 3+ dependent tasks (`blocked_by`), shared fact deduplication (`board_post`), or
    iterative `verifier` review loops: call `swarm_start`.
- Work directly only on single-file small edits, single-command checks, or strictly
  serial single-step tasks. Reassess after discovery and integrate prerequisites first.
- Choose `role` from `# Experts` below; Omit role if no expert fits. Keep prompts
  self-contained with context, boundaries, commands/checks and expected evidence. Match
  `reasoning_effort` to difficulty, avoid overly short `timeout_seconds` (omit to use
  the configured default or pass >=300s for non-trivial work), and pass `mcp_servers`
  only when needed. Review diffs and run integrated checks before returning one verified
  summary.
"""
# description 的最大长度（参数校验）
MAX_SUBAGENT_DESCRIPTION_CHARS = 200
# prompt 的最大长度，防止一次塞入离谱的大段文本
MAX_SUBAGENT_PROMPT_CHARS = 32_000
# 单次调用允许指定的最大超时（秒）；实际还会受 SubagentManager.timeout_seconds 上限约束
MAX_SUBAGENT_TIMEOUT_SECONDS = 3600


class SubagentArgs(TaskSpec):
    """subagent 工具的参数：简短说明 + 完整的子任务指令。"""

    description: str = Field(
        description="3-5 个词的简短任务说明，用于展示和审计（不替代 prompt）。"
    )
    prompt: str = Field(
        description=(
            "子代理要执行的完整任务指令。子代理看不到父会话历史，必须自包含，并写清期望的最终输出。"
        )
    )
    model: str | None = Field(
        default=None,
        description=(
            "可选：子代理使用的模型名/ID（与当前配置同一接口和 base_url）。"
            "省略时继承父会话当前模型。"
        ),
    )
    reasoning_effort: str | None = Field(
        default=None,
        description=(
            "可选：子代理的思考强度（如 off / low / medium / high / auto）；"
            "省略时继承专家或父会话设置。简单单测或样式改动建议用 low/medium，复杂实现用 high。"
        ),
    )
    isolation: Literal["none", "worktree"] | None = Field(
        default=None,
        description=(
            "可选：worktree = 在独立 git worktree（分支 xsgent/<label>）里工作，适合与其他"
            "子代理并行改文件；完成后返回 diff 摘要与应用命令。省略时用专家默认值（通常 none）。"
        ),
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_SUBAGENT_TIMEOUT_SECONDS,
        description=(
            "可选：本次子代理的超时上限（秒，受全局配置上限约束）；"
            "建议省略以沿用默认超时，非极简任务不要设为 <300s，避免模型思考未完即被取消。"
        ),
    )
    mcp_servers: list[str] | None = Field(
        default=None,
        description=(
            "可选：显式允许子代理访问的 MCP 服务器名列表。默认不向子代理传外部 MCP 工具"
            "以节省上下文；只有任务确实需要查询记忆库或外部服务时再传入对应服务器名。"
        ),
    )
    wait: bool = Field(
        default=True,
        description=(
            "可选：默认 true 同步等待最终结果。设为 false 时立即返回句柄 "
            "{agent_id, worktree_id, state, next_action}，"
            "便于并发做别的事或用 agent_wait/agent_logs 管理。"
        ),
    )
    keep_alive: bool = Field(
        default=False,
        description=(
            "可选：设为 true 时完成后进入 idle（零 token 驻留，不占执行槽位），"
            "后续可用 agent_send 继续追问并复用同一上下文与 worktree。"
        ),
    )
    worktree_id: str | None = Field(
        default=None,
        description="可选：显式绑定或复用已有的 worktree_id（如延续上一个子代理的改动）。",
    )
    task_id: str | None = Field(
        default=None,
        description="可选：关联的任务 ID，会记录到 worktree 归属与审计快照。",
    )

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned in ("auto", "default"):
            return "auto"  # 显式要求清空思考参数（区别于 None=继承父级）
        normalized = normalize_reasoning_effort(value)
        if normalized is None:
            raise ValueError("reasoning_effort 不能为空")
        return normalized

    @field_validator("mcp_servers")
    @classmethod
    def _validate_mcp_servers(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            name = item.strip()
            if not name:
                raise ValueError("mcp_servers 不能包含空服务器名")
            if name not in cleaned:
                cleaned.append(name)
        return cleaned

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_model_name(value, "model")

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("description 不能为空")
        if len(cleaned) > MAX_SUBAGENT_DESCRIPTION_CHARS:
            raise ValueError(f"description 不能超过 {MAX_SUBAGENT_DESCRIPTION_CHARS} 个字符")
        return cleaned

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt 不能为空")
        if len(cleaned) > MAX_SUBAGENT_PROMPT_CHARS:
            raise ValueError(f"prompt 不能超过 {MAX_SUBAGENT_PROMPT_CHARS} 个字符")
        return cleaned


# 6 个子 Agent 正交控制小工具
AGENT_LIST_TOOL = "agent_list"
AGENT_STATUS_TOOL = "agent_status"
AGENT_LOGS_TOOL = "agent_logs"
AGENT_SEND_TOOL = "agent_send"
AGENT_WAIT_TOOL = "agent_wait"
AGENT_STOP_TOOL = "agent_stop"
AGENT_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        AGENT_LIST_TOOL,
        AGENT_STATUS_TOOL,
        AGENT_LOGS_TOOL,
        AGENT_SEND_TOOL,
        AGENT_WAIT_TOOL,
        AGENT_STOP_TOOL,
    }
)


class AgentListArgs(BaseModel):
    state: str | None = Field(
        default=None, description="可选：按状态过滤（running / idle / completed / failed 等）"
    )


class AgentIdArgs(BaseModel):
    agent_id: str = Field(description="子代理短标签 agent_id、child_id 或关联的 task_id")


class AgentLogsArgs(BaseModel):
    agent_id: str = Field(description="子代理短标签 agent_id、child_id 或关联的 task_id")
    since: int = Field(default=0, ge=0, description="游标：只返回 seq > since 的增量事件")
    tail: int = Field(default=15, ge=1, le=200, description="最多返回的最新事件条数")


class AgentSendArgs(BaseModel):
    agent_id: str = Field(description="子代理短标签 agent_id、child_id 或关联的 task_id")
    text: str = Field(description="要投递给子代理的指令或补充信息")
    wake: bool = Field(
        default=True,
        description="true：idle 目标立即唤醒执行新轮；false：仅写入 inbox 不触发模型调用。",
    )


class AgentWaitArgs(BaseModel):
    agent_ids: list[str] = Field(description="要等待的 agent_id / child_id 列表")
    until: Literal["done", "idle", "any"] = Field(
        default="done",
        description="done：全员到达稳态（idle/终态）；idle：同 done；any：任一到达稳态即返回。",
    )
    timeout_seconds: int = Field(default=300, ge=0, le=3600, description="最多等待秒数")


class AgentStopArgs(BaseModel):
    agent_id: str = Field(description="子代理短标签 agent_id、child_id 或关联的 task_id")
    close: bool = Field(
        default=False,
        description="true：彻底关闭 idle/活跃句柄（有改动的 worktree 保留为 committed）。",
    )


def agent_control_schemas(*, include_mutating: bool = True) -> list[ChatCompletionToolParam]:
    defs: list[tuple[str, str, type[BaseModel]]] = [
        (
            AGENT_LIST_TOOL,
            "列出当前会话的子代理句柄（状态、角色、worktree、inbox、耗时）。只读。",
            AgentListArgs,
        ),
        (
            AGENT_STATUS_TOOL,
            "查看单个子代理句柄详情、token、结果摘要及关联 worktree 状态。只读。",
            AgentIdArgs,
        ),
        (
            AGENT_LOGS_TOOL,
            "按游标读取子代理增量事件日志，返回 next_since 游标。只读。",
            AgentLogsArgs,
        ),
        (
            AGENT_WAIT_TOOL,
            "等待一个或多个异步子代理到达稳态（done/idle/any），避免轮询。",
            AgentWaitArgs,
        ),
    ]
    if include_mutating:
        defs.extend(
            [
                (
                    AGENT_SEND_TOOL,
                    "向 idle/running 子代理发送消息（wake=false 只入队不烧 token）。",
                    AgentSendArgs,
                ),
                (AGENT_STOP_TOOL, "停止或关闭子代理句柄（保留有改动的 worktree）。", AgentStopArgs),
            ]
        )
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": model.model_json_schema(),
            },
        }
        for name, desc, model in defs
    ]


def delegation_schemas(
    depth: int, *, include_control: bool = True, include_mutating: bool = True
) -> list[ChatCompletionToolParam]:
    """主会话可按需启动蜂群并使用正交控制小工具；子会话只可继续一次性委派。"""
    tools: list[ChatCompletionToolParam] = [subagent_tool_schema()]
    if include_control:
        tools.extend(agent_control_schemas(include_mutating=include_mutating))
    if depth == 0:
        tools.append(swarm_start_schema())
    return tools


def subagent_tool_schema() -> ChatCompletionToolParam:
    """生成发给模型的 subagent 工具定义（与注册表工具同格式）。"""
    return {
        "type": "function",
        "function": {
            "name": SUBAGENT_TOOL_NAME,
            "description": SUBAGENT_TOOL_DESCRIPTION,
            "parameters": SubagentArgs.model_json_schema(),
        },
    }


class SubagentManager:
    """一棵委派树共享的容量池、深度策略与标签序号。

    容量检查与占用都是同步操作（事件循环里没有 await），因此不会出现两个任务同时
    读到同一个名额的空档；活跃数只统计正在执行的一次性子代理，不限制累计 Token。
    """

    def __init__(
        self,
        *,
        max_depth: int = DEFAULT_MAX_SUBAGENT_DEPTH,
        max_active: int = DEFAULT_MAX_ACTIVE_SUBAGENTS,
        timeout_seconds: float = DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    ) -> None:
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise ValueError("max_depth 必须是非负整数")
        if isinstance(max_active, bool) or not isinstance(max_active, int) or max_active < 1:
            raise ValueError("max_active 必须是正整数")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds 必须是正数")
        self.max_depth = max_depth
        self.max_active = max_active
        self.timeout_seconds = float(timeout_seconds)
        self._active = 0
        self._label_seq = 0

    @property
    def active(self) -> int:
        """当前正在执行的一次性子代理数量。"""
        return self._active

    def can_delegate(self, depth: int) -> bool:
        """给定执行者深度，是否还允许派生下一层子代理。"""
        return depth < self.max_depth

    def try_acquire(self) -> bool:
        """尝试占一个活跃名额；满了返回 False（不排队）。"""
        if self._active >= self.max_active:
            return False
        self._active += 1
        return True

    def release(self) -> None:
        """释放一个活跃名额。"""
        if self._active <= 0:
            raise RuntimeError("子代理名额已经为空，不能重复释放")
        self._active -= 1

    def next_label(self) -> str:
        """分配一个树内唯一的展示/审计标签，例如 subagent-1。"""
        self._label_seq += 1
        return f"subagent-{self._label_seq}"

    def limit_error(self) -> str:
        """容量满时回传给模型的错误文本（带稳定错误码）。"""
        return (
            f"错误：AGENT_LIMIT_REACHED：同时运行的子代理已达上限 {self.max_active}，"
            "本次 subagent 调用没有执行（不排队）。"
            "等待已运行的子代理结束后再试，或自己完成该任务。"
        )
