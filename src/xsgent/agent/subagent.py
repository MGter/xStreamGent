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
    "Delegate one self-contained task to a one-shot subagent that starts with a fresh "
    "context. It inherits the current permission state (never wider) and builtin tools "
    "(external MCP tools are excluded by default to save context; pass mcp_servers if needed), "
    "and cannot delegate further once the depth limit is reached. Only its final answer "
    "is returned as the tool result; it cannot ask the user questions. Give complete, "
    "self-contained instructions, declare disjoint write_scopes when running parallel writers, "
    "and give each subagent one independently verifiable outcome."
)
# 可委派时追加到系统提示词里的说明
SUBAGENT_SYSTEM_NOTE = """
# Autonomous task orchestration
- Honor user constraints including plan-only and solo requests. In swarm mode follow the swarm
  instructions. Otherwise decide autonomously whether to use `subagent` within the authorized
  task. No separate planning command is needed. Preserve all permission and approval rules.
- Batch independent read-only tools in one reply to map dependencies, interfaces and risks.
  Reassess after discovery and whenever dependencies change. Work directly on quick or tightly
  coupled tasks. Delegate when parallel progress, specialist knowledge, isolated investigation
  or independent verification outweigh startup and integration costs. File count and todo length
  alone never determine delegation.
- Track delegated outcomes, dependencies and acceptance checks in `todo_write`. Send independent
  read-only investigations together. Resolve shared contracts first, then dispatch ready
  implementations and independent tests together in one reply. Review and integrate prerequisites
  before starting dependent tasks. Serialize overlapping edits.
- Choose `role` by expert description and tool scope. Prefer read-only experts for investigation
  or review. Omit role if no expert fits. Include context, boundaries, checks and expected evidence.
  Match reasoning_effort to difficulty. Pass mcp_servers only when needed. Give parallel writers
  disjoint `write_scopes` and isolation="worktree". If isolation is unavailable, serialize writes.
- Review results and diffs, apply accepted changes and run integrated checks. On failure, inspect
  the cause, narrow or reassign the task, or finish directly. Report one verified summary.
"""
# description 的最大长度（参数校验）
MAX_SUBAGENT_DESCRIPTION_CHARS = 200
# prompt 的最大长度，防止一次塞入离谱的大段文本
MAX_SUBAGENT_PROMPT_CHARS = 32_000
# 单次调用允许指定的最大超时（秒）；实际还会受 SubagentManager.timeout_seconds 上限约束
MAX_SUBAGENT_TIMEOUT_SECONDS = 3600


class SubagentArgs(BaseModel):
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
    role: str | None = Field(
        default=None,
        description=(
            "可选：常驻专家名（见系统提示词 Experts 段），子代理带上该专家的角色设定、"
            "默认 skill、工具范围与模型。"
        ),
    )
    isolation: Literal["none", "worktree"] | None = Field(
        default=None,
        description=(
            "可选：worktree = 在独立 git worktree（分支 xsgent/<label>）里工作，适合与其他"
            "子代理并行改文件；完成后返回 diff 摘要与应用命令。省略时用专家默认值（通常 none）。"
        ),
    )
    write_scopes: list[str] | None = Field(
        default=None,
        description=(
            "可选：声明该子代理允许修改的文件或目录路径列表（例如 ['src/foo.py', "
            "'tests/test_foo.py']）。并行委派多个可写子代理时建议显式列出且互不重叠，"
            "宿主会注入硬边界说明并检测范围重叠。"
        ),
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_SUBAGENT_TIMEOUT_SECONDS,
        description=(
            "可选：本次子代理的超时上限（秒，受全局配置上限约束）；省略时使用默认超时。"
        ),
    )
    mcp_servers: list[str] | None = Field(
        default=None,
        description=(
            "可选：显式允许子代理访问的 MCP 服务器名列表。默认不向子代理传外部 MCP 工具"
            "以节省上下文；只有任务确实需要查询记忆库或外部服务时再传入对应服务器名。"
        ),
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

    @field_validator("write_scopes")
    @classmethod
    def _validate_write_scopes(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            scope = item.strip()
            if not scope:
                raise ValueError("write_scopes 不能包含空路径")
            if scope not in cleaned:
                cleaned.append(scope)
        return cleaned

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
