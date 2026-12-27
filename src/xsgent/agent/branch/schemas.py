"""统一分支协作引擎的 9 个正交工具 Schema、可见性矩阵与静态系统提示词模板（设计 0017 §5）。

工具清单（取代旧 17 个 subagent / swarm 工具）：
  branch_spawn, branch_list, branch_logs, branch_send, branch_wait, branch_stop,
  signal_emit, facts_read, branch_review
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from xsgent.agent.branch.models import (
    ACCEPTANCE_ID_PATTERN,
    MAX_ACCEPTANCE_ITEMS,
    MAX_SIGNAL_SUMMARY_CHARS,
    AcceptanceKind,
    Confidence,
    ContextMode,
    ReviewReasonClass,
    ReviewVerdict,
    RouteMode,
    SignalKind,
    Urgency,
    WaitUntil,
)
from xsgent.config import normalize_model_name, normalize_reasoning_effort

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

# ---- 工具名常量 --------------------------------------------------------------------

BRANCH_SPAWN_TOOL = "branch_spawn"
BRANCH_LIST_TOOL = "branch_list"
BRANCH_LOGS_TOOL = "branch_logs"
BRANCH_SEND_TOOL = "branch_send"
BRANCH_WAIT_TOOL = "branch_wait"
BRANCH_STOP_TOOL = "branch_stop"
SIGNAL_EMIT_TOOL = "signal_emit"
FACTS_READ_TOOL = "facts_read"
BRANCH_REVIEW_TOOL = "branch_review"

BRANCH_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        BRANCH_LIST_TOOL,
        BRANCH_LOGS_TOOL,
        BRANCH_SEND_TOOL,
        BRANCH_WAIT_TOOL,
        BRANCH_STOP_TOOL,
    }
)
BRANCH_TOOL_NAMES: frozenset[str] = BRANCH_CONTROL_TOOLS | frozenset(
    {BRANCH_SPAWN_TOOL, SIGNAL_EMIT_TOOL, FACTS_READ_TOOL, BRANCH_REVIEW_TOOL}
)

RoleKind = Literal["trunk", "branch", "explorer", "verifier", "router"]

BRANCH_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
RESERVED_BRANCH_NAMES: frozenset[str] = frozenset({"trunk", "all", "coordinator", "router"})
MAX_BRANCH_DESCRIPTION_CHARS = 200
MAX_BRANCH_PROMPT_CHARS = 32_000
MAX_BRANCH_TIMEOUT_SECONDS = 3600


def _clean_unique_str_list(value: list[str] | None, field_name: str) -> list[str] | None:
    if value is None:
        return None
    cleaned: list[str] = []
    for item in value:
        text = item.strip()
        if not text:
            raise ValueError(f"{field_name} 不能包含空项")
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


# ---- 9 个工具的 Pydantic 参数模型 ---------------------------------------------------


class AcceptanceItemInput(BaseModel):
    """单条结构化验收断言输入（最多 MAX_ACCEPTANCE_ITEMS 条，设计 0028 §7.1）。"""

    id: str = Field(description='简短唯一标识（小写字母/数字/-/_，如 "a1"、"ng1"）。')
    statement: str = Field(description="可核对的具体断言（行为、边界或明确不做项）。")
    kind: AcceptanceKind = Field(
        default="behavior",
        description="behavior=预期行为；boundary=边界/异常约束；non_goal=明确不做项。",
    )
    evidence: str = Field(default="", description="可选：预期验证命令或证据路径。")

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not ACCEPTANCE_ID_PATTERN.fullmatch(cleaned):
            raise ValueError(f"acceptance item id 不合法：{value!r}")
        return cleaned

    @field_validator("statement")
    @classmethod
    def _validate_statement(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 500:
            raise ValueError("statement 长度必须在 1~500 字符之间")
        return cleaned


class ReviewItemVerdictInput(BaseModel):
    """`branch_review` 对单条验收断言的举证项。"""

    id: str = Field(description="对应 acceptance_items 中的条目 id。")
    verdict: ReviewVerdict = Field(description="pass=满足；fail=不满足；unverifiable=无法核验。")
    evidence: str = Field(default="", description="具体核验依据（文件路径/行号/diff 片段/事实）。")

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("review item id 不能为空")
        return cleaned


class BranchSpawnArgs(BaseModel):
    """`branch_spawn`：切出新分支。"""

    name: str | None = Field(
        default=None,
        description=(
            "可选：体现任务的短名（如 fix-auth，小写字母/数字/-/_）；省略时自动分配 branch-N。"
        ),
    )
    description: str = Field(
        description="用动宾短语概括任务（如「排查登录超时」），用于分支表展示与路由判断。"
    )
    prompt: str = Field(
        description=(
            "完整的探索/执行指令与预期证据。clean/summary 模式下必须自包含；"
            "请列明交付物、验证入口与可独立交接的边界。"
        )
    )
    role: str | None = Field(
        default=None,
        description="可选：已注册的专家名。普通开发省略此项，不要填 general。",
    )
    hypothesis: str = Field(
        default="",
        description=(
            "可选：长线排障/探索时本分支负责验证的核心假设，供决策分叉做精准路由与证伪判断。"
        ),
    )
    context: ContextMode | None = Field(
        default=None,
        description=(
            "可选：记忆起点（上下文切枝方式；身份始终是 Trunk 树下的独立分支）："
            "clean=全新干净起点+精简事实账本（适合简单独立短任务，防历史锚定）；"
            "summary=带交接摘要的轻分支，附加主干核心目标、前置分支结论与事实账本；"
            "fork=从主干安全闭合边界原地复制完整前缀快照（同模型可命中 Prompt Cache，"
            "适合深度推理中途原地分叉）。"
            "省略时沿用配置 branch_default_context（默认 summary）"
            "或当前模式预设（如 /swarm 默认 fork）。"
        ),
    )
    wait: bool = Field(
        default=True,
        description=(
            "true=同步等待最终结果（适合简单单次委派）；false=立即返回句柄供并发推进与热协作。"
        ),
    )
    queue_if_full: bool = Field(
        default=False,
        description="满槽时自动排队并立即返回句柄。/swarm 下异步派工默认开启。",
    )
    context_soft_limit: int = Field(
        default=160_000,
        ge=1,
        description="子分支提前压缩的软阈值（token），不扩大模型窗口。",
    )
    keep_alive: bool = Field(
        default=False,
        description=(
            "true=完成后进入 idle（零 token 驻留，不占活跃槽位），"
            "后续可用 branch_send 复用上下文与 worktree。"
        ),
    )
    depends_on: list[str] | None = Field(
        default=None,
        description=(
            "可选：前置依赖的 branch_id 列表；"
            "依赖未完成前以 queued 状态零消耗待命，完成后自动拉起。"
        ),
    )
    write_scopes: list[str] | None = Field(
        default=None,
        description="预期修改的相对文件或目录。与在途分支重叠时串行执行，包括独立 worktree。",
    )
    acceptance: str = Field(
        default="",
        description="可选：完成验收标准、验证命令与预期证据。",
    )
    acceptance_items: list[AcceptanceItemInput] | None = Field(
        default=None,
        max_length=MAX_ACCEPTANCE_ITEMS,
        description="可选：结构化验收条目列表（最多 8 条，含 behavior/boundary/non_goal）。",
    )
    isolation: Literal["none", "worktree"] | None = Field(
        default=None,
        description=(
            "可选：worktree=独立 git worktree 隔离写操作；省略时沿用专家默认（通常 none）。"
        ),
    )
    worktree_id: str | None = Field(
        default=None,
        description="可选：显式绑定或复用已有的 worktree_id。",
    )
    verify: bool = Field(
        default=False,
        description=(
            "可选：true 时分支完成后自动拉起 verifier 分支复核，不通过则自动带意见退回原分支续修。"
        ),
    )
    model: str | None = Field(
        default=None,
        description="可选：覆盖模型名；省略时按专家→会话分支默认→全局分支默认→父会话继承。",
    )
    reasoning_effort: str | None = Field(
        default=None,
        description="可选：思考强度（off/low/medium/high/auto）。",
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_BRANCH_TIMEOUT_SECONDS,
        description="可选：超时上限（秒）。",
    )
    mcp_servers: list[str] | None = Field(
        default=None,
        description="可选：显式授权该分支访问的 MCP 服务器名列表。",
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lstrip("@").lower()
        if not cleaned:
            return None
        if not BRANCH_NAME_PATTERN.fullmatch(cleaned) or cleaned in RESERVED_BRANCH_NAMES:
            raise ValueError(
                f"分支名 {value!r} 不合法：须为小写字母/数字开头，"
                "仅含小写字母/数字/-/_，最长 48 字符，且不能为保留名"
            )
        return cleaned

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("description 不能为空")
        if len(cleaned) > MAX_BRANCH_DESCRIPTION_CHARS:
            raise ValueError(f"description 不能超过 {MAX_BRANCH_DESCRIPTION_CHARS} 个字符")
        return cleaned

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt 不能为空")
        if len(cleaned) > MAX_BRANCH_PROMPT_CHARS:
            raise ValueError(f"prompt 不能超过 {MAX_BRANCH_PROMPT_CHARS} 个字符")
        return cleaned

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_model_name(value, "model")

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned in ("auto", "default"):
            return "auto"
        normalized = normalize_reasoning_effort(value)
        if normalized is None:
            raise ValueError("reasoning_effort 不能为空")
        return normalized

    @field_validator("depends_on")
    @classmethod
    def _validate_depends_on(cls, value: list[str] | None) -> list[str] | None:
        return _clean_unique_str_list(value, "depends_on")

    @field_validator("write_scopes")
    @classmethod
    def _validate_write_scopes(cls, value: list[str] | None) -> list[str] | None:
        return _clean_unique_str_list(value, "write_scopes")

    @field_validator("mcp_servers")
    @classmethod
    def _validate_mcp_servers(cls, value: list[str] | None) -> list[str] | None:
        return _clean_unique_str_list(value, "mcp_servers")

    @field_validator("acceptance_items")
    @classmethod
    def _validate_acceptance_items(
        cls, value: list[AcceptanceItemInput] | None
    ) -> list[AcceptanceItemInput] | None:
        if value is None:
            return None
        ids = [item.id for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("acceptance_items 中存在重复条目 id")
        return value

    @model_validator(mode="after")
    def _require_acceptance_when_verify(self) -> BranchSpawnArgs:
        if self.verify and not self.acceptance.strip() and not self.acceptance_items:
            raise ValueError("verify=true 时必须提供非空 acceptance 或至少一条 acceptance_items")
        return self


class BranchListArgs(BaseModel):
    """`branch_list`：列出分支紧凑状态表。"""

    state: str | None = Field(
        default=None,
        description=(
            "可选：按状态过滤（queued / running / awaiting_review / "
            "idle / completed / blocked 等）。"
        ),
    )


class BranchLogsArgs(BaseModel):
    """`branch_logs`：按游标读取分支增量事件流。"""

    branch_id: str = Field(description="目标分支 branch_id 或完整 child_id。")
    since: int = Field(default=0, ge=0, description="游标：只返回 seq > since 的增量事件。")
    tail: int = Field(default=15, ge=1, le=200, description="最多返回的最新事件条数。")


class BranchSendArgs(BaseModel):
    """`branch_send`：向活跃/驻留分支投递步间消息或硬转向。"""

    branch_id: str = Field(description="目标分支 branch_id 或完整 child_id。")
    text: str = Field(description="要投递的指令或补充情报。")
    urgency: Urgency = Field(
        default="soft",
        description="soft=下一步工具边界自然吸收（默认）；hard=尝试打断当前流式生成立即重算。",
    )
    wake: bool = Field(
        default=True,
        description="目标处于 idle 或 paused 时，true 唤醒执行新轮，false 只写入信箱。",
    )

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text 不能为空")
        return cleaned


class BranchWaitArgs(BaseModel):
    """等待分支稳态、信号或验收；主干遇用户插话或紧急转向提前返回 interrupted_by。"""

    branch_ids: list[str] | None = Field(
        default=None,
        description="可选：要等待的 branch_id 列表；省略时默认监听当前所有未结束分支。",
    )
    until: WaitUntil = Field(
        default="done",
        description="done=全员达稳态；any=任一达稳态；signal=出现新信号；review=出现新验收结论。",
    )
    timeout_seconds: int = Field(default=300, ge=0, le=3600, description="最多等待秒数。")


class BranchStopArgs(BaseModel):
    """`branch_stop`：停止或彻底关闭分支（绝不自动删除有改动的 worktree）。"""

    branch_id: str = Field(description="目标分支 branch_id 或完整 child_id。")
    reason: str = Field(default="", description="可选：停止原因说明。")
    pause: bool = Field(
        default=False, description="暂停并保留现场，后续通过 branch_send(wake=true) 继续。"
    )
    close: bool = Field(
        default=False,
        description="true=彻底关闭为 closed；false=停止当前执行置为 cancelled。",
    )

    @model_validator(mode="after")
    def _validate_pause(self) -> BranchStopArgs:
        if self.pause and self.close:
            raise ValueError("pause 与 close 不能同时启用")
        return self


class SignalEmitArgs(BaseModel):
    """`signal_emit`：Trunk 与所有 Branch 共有的非阻塞阶段信号原语。"""

    kind: SignalKind = Field(
        description=(
            "信号类型：evidence=关键证据/强线索；fact=可复用客观事实（建议配 fact_key）；"
            "falsified=某假设已被证伪；blocker=关键阻塞；pivot=建议转变排查方向。"
        )
    )
    summary: str = Field(
        description=(
            f"1~{MAX_SIGNAL_SUMMARY_CHARS} 字高密度发现，写清结论与关键数据，不贴千行原始日志。"
        )
    )
    source: str = Field(description="证据来源（命令/主机/文件路径/行号），便于核验。")
    fact_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="可选：去重事实键（如 node-a:drop-layer），同键更新全局 FactLedger。",
    )
    confidence: Confidence = Field(default="medium", description="证据置信度。")
    route: RouteMode = Field(
        default="auto",
        description=(
            "auto=交由后台异步决策分叉定向路由给相关分支（零阻塞）；"
            "trunk=直报主干；none=仅记入事实账本。"
        ),
    )
    fork_context: bool = Field(
        default=False,
        description=(
            "可选：true 时路由分叉携带主干前缀快照（适合隐含语境复杂的线索），"
            "默认 false 使用轻量微路由。"
        ),
    )
    target_hint: list[str] | None = Field(
        default=None,
        description="可选：提示路由分叉优先考虑的 branch_id 列表（仅供参考，不限制其他相关分支）。",
    )

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > MAX_SIGNAL_SUMMARY_CHARS:
            raise ValueError(f"summary 长度必须在 1~{MAX_SIGNAL_SUMMARY_CHARS} 字符之间")
        return cleaned

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("source 不能为空")
        return cleaned

    @field_validator("target_hint")
    @classmethod
    def _validate_target_hint(cls, value: list[str] | None) -> list[str] | None:
        return _clean_unique_str_list(value, "target_hint")


class VerifierSignalEmitArgs(SignalEmitArgs):
    """`verifier` 分支专用受限 `signal_emit` 参数（仅允许 `blocker` / `fact`）。"""

    kind: Literal["fact", "blocker"] = Field(  # type: ignore[assignment]
        description="verifier 仅允许发射 fact（可复用事实）或 blocker（关键阻塞）信号。"
    )


class FactsReadArgs(BaseModel):
    """`facts_read`：读取全局去重事实账本与增量信号流（只读）。"""

    facts_only: bool = Field(
        default=True,
        description="true=只看去重后的最新事实账本；false=附带增量信号流。",
    )
    since_signal: int = Field(
        default=0,
        ge=0,
        description="游标：只看 seq > since_signal 的信号。",
    )


class BranchReviewArgs(BaseModel):
    """`branch_review`：仅 `verifier` 分支持有的结构化验收结论提交工具。"""

    branch_id: str = Field(description="待验收的 branch_id。")
    approve: bool = Field(description="true=验收通过；false=退回原分支继续修复。")
    feedback: str = Field(
        default="",
        description="具体验收结论或可执行修改意见（approve=false 时必填）。",
    )
    reason_class: ReviewReasonClass | None = Field(
        default=None,
        description=(
            "可选（approve=false 时建议必填）：退回原因分类——"
            "intent_mismatch / missing_item / scope_creep / "
            "integration_conflict / over_engineering / test_gap。"
        ),
    )
    reran_checks: bool | None = Field(
        default=None,
        description="可选遥测：本轮验收是否重新运行了开发分支已报告的 pytest/ruff/pyright 等检查。",
    )
    items: list[ReviewItemVerdictInput] | None = Field(
        default=None,
        description="可选（目标含 acceptance_items 时逐条对应）：逐条判定结论与证据。",
    )

    @model_validator(mode="after")
    def _require_feedback_on_reject(self) -> BranchReviewArgs:
        if not self.approve and not self.feedback.strip():
            raise ValueError("approve=false 时必须填写具体的 feedback 修改意见")
        return self

    @model_validator(mode="after")
    def _validate_items_consistency(self) -> BranchReviewArgs:
        if not self.items:
            return self
        seen: set[str] = set()
        for item in self.items:
            if item.id in seen:
                raise ValueError(f"items 中存在重复条目 id：{item.id!r}")
            seen.add(item.id)
        if self.approve:
            bad = [f"{i.id}={i.verdict}" for i in self.items if i.verdict != "pass"]
            if bad:
                raise ValueError(
                    f"items 中存在未通过条目（{', '.join(bad)}），不得提交 approve=true"
                )
        return self


# ---- Schema 生成与角色可见性矩阵（§5.2） -------------------------------------------


def _tool_schema(name: str, description: str, model: type[BaseModel]) -> ChatCompletionToolParam:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": model.model_json_schema(),
        },
    }


def branch_tool_schemas(
    role_kind: RoleKind,
    *,
    depth: int = 0,
    max_branch_depth: int = 2,
    read_only: bool = False,
) -> list[ChatCompletionToolParam]:
    """按 §5.2 工具可见性矩阵构造协作工具 Schema 列表。

    - ``router``：无任何工具（纯单轮 Structured Output）。
    - ``verifier``：``signal_emit``（``fact`` / ``blocker``）、``facts_read``、``branch_review``。
    - ``explorer``：``signal_emit``、``facts_read``。
    - ``branch``：``signal_emit``、``facts_read``；深度未达上限且非只读时可用管理与派生工具。
    - ``trunk``：深度允许时含 6 个分支工具，另有 ``signal_emit``、``facts_read``。
    """
    if role_kind == "router":
        return []

    tools: list[ChatCompletionToolParam] = []
    can_spawn = depth < max_branch_depth
    if (role_kind == "trunk" and can_spawn) or (
        role_kind == "branch" and can_spawn and not read_only
    ):
        tools.extend(_branch_mgmt_schemas(include_stop=True))

    if role_kind == "verifier":
        tools.append(
            _tool_schema(
                SIGNAL_EMIT_TOOL,
                "非阻塞发射 fact 或 blocker 信号写入全局事实账本（不等验收结束）。",
                VerifierSignalEmitArgs,
            )
        )
        tools.append(
            _tool_schema(
                FACTS_READ_TOOL,
                "只读读取全局去重事实账本与增量信号流。",
                FactsReadArgs,
            )
        )
        tools.append(
            _tool_schema(
                BRANCH_REVIEW_TOOL,
                "提交待验收分支的结构化验收结论（approve=true 通过；false 退回原分支续修）。",
                BranchReviewArgs,
            )
        )
        return tools

    tools.append(
        _tool_schema(
            SIGNAL_EMIT_TOOL,
            "非阻塞发射阶段性证据/事实/证伪/阻塞/转向信号；不阻塞当前推理，可异步路由给相关分支。",
            SignalEmitArgs,
        )
    )
    tools.append(
        _tool_schema(
            FACTS_READ_TOOL,
            "只读读取全局去重事实账本与增量信号流。",
            FactsReadArgs,
        )
    )
    return tools


def _branch_mgmt_schemas(*, include_stop: bool = True) -> list[ChatCompletionToolParam]:
    defs: list[tuple[str, str, type[BaseModel]]] = [
        (
            BRANCH_SPAWN_TOOL,
            "切出独立子分支（clean/summary/fork、wait/keep_alive、depends_on、worktree、verify）。",
            BranchSpawnArgs,
        ),
        (
            BRANCH_LIST_TOOL,
            "列出分支紧凑状态表（状态、stale、步数、inbox、信号计数、worktree）与槽位余量。只读。",
            BranchListArgs,
        ),
        (
            BRANCH_LOGS_TOOL,
            "按游标读取指定分支的增量事件流。只读。",
            BranchLogsArgs,
        ),
        (
            BRANCH_SEND_TOOL,
            "向活跃或驻留分支投递步间消息（urgency=soft 步间吸收，hard 尝试打断当前生成重算）。",
            BranchSendArgs,
        ),
        (
            BRANCH_WAIT_TOOL,
            "零轮询等待分支稳态（done/any）、信号（signal）或验收（review）。"
            "主干收到用户插话、紧急转向或后台命令结果时提前返回 interrupted_by。",
            BranchWaitArgs,
        ),
    ]
    if include_stop:
        defs.append(
            (
                BRANCH_STOP_TOOL,
                "暂停、停止或关闭指定分支。暂停后可用 branch_send 继续。保留有改动的 worktree。",
                BranchStopArgs,
            )
        )
    return [_tool_schema(name, desc, model) for name, desc, model in defs]


def allowed_worktree_tools(role_kind: RoleKind, *, read_only: bool = False) -> frozenset[str]:
    """按 §5.2 矩阵返回某角色可见的 worktree_* 工具集合。"""
    if role_kind == "router":
        return frozenset()
    if role_kind == "trunk" and not read_only:
        return frozenset(
            {"worktree_list", "worktree_status", "worktree_diff", "worktree_apply", "worktree_rm"}
        )
    return frozenset({"worktree_list", "worktree_status", "worktree_diff"})


# ---- 静态系统提示词模板（§5.3，前缀缓存友好，严禁中途突变） -----------------------

TRUNK_NOTE = """
# Unified Branch Collaboration (Cognitive Git)
You are the Trunk (depth=0) holding global strategy, hypothesis convergence and final synthesis.
Use the unified branch tools directly when helpful—no mode switch is needed:
- Single small step or quick check: work directly.
- Independent short task: `branch_spawn(wait=true, context="clean")`.
- Parallel multi-hypothesis triage or complex edits:
  * Launch concurrent branches with `branch_spawn(wait=false, keep_alive=true, hypothesis="...")`.
  * Pass `depends_on=[...]` to queue downstream work with zero tokens until prerequisites finish.
  * Pass `isolation="worktree"` for disjoint concurrent edits and `verify=true` for automatic
    verifier review loops (rejections reuse the same branch context and worktree).
    For structured acceptance, pass `acceptance_items=[{id, statement, kind, evidence}]`
    so verifier must submit per-item `items` verdicts.
  * Context modes: omit to follow `branch_default_context` (`summary` by default; `fork` in
    `/swarm` presets); explicitly pass `clean`, `summary` or `fork` (safe closed-prefix snapshot
    that hits Prompt Cache on the same model) to override.
  * Emit reusable findings mid-flight with `signal_emit` (non-blocking) and read deduplicated
    state via `facts_read`. Use `branch_wait(until="any"|"done"|"signal"|"review")` instead of
    polling.
""".strip()

BRANCH_NOTE = """
# Branch Context
You are branch `{branch_id}` working under Trunk.{hypothesis_line}
- When you uncover decisive evidence, a reusable fact (set `fact_key`), a falsified hypothesis,
  a blocker or a needed pivot, call `signal_emit` immediately—do NOT wait until finishing.
- Mid-run step-boundary messages may arrive as `[分支情报]`, `[父级指令]`, `[假设可能已证伪]` or
  `[验收退回意见]`. Incorporate new evidence dynamically instead of blindly repeating an old path.
- Before ending, summarize concrete findings, modified files/worktree (if any) and evidence.
""".strip()

VERIFIER_NOTE = (
    """
# Branch Verifier (Intent & Entropy Gate)
You are verifier branch `{branch_id}` reviewing `{target_branch_id}`.{acceptance_line}
- Your job is ONLY to verify what the dev branch cannot self-prove:
  1) Upward (Intent): check every acceptance criterion (behavior, boundary, non-goals)
     against actual diff/code—catch misunderstandings, silent shortcuts, or missing items.
  2) Downward (Entropy & Scope): inspect reported worktree/integration facts and `worktree_diff`
     for scope creep, parallel implementations, defensive bloat, or architectural violations.
- Do NOT re-run full test/lint/type suites (pytest/ruff/pyright) already reported in the target
  branch summary, do NOT write new test scripts, and do NOT edit source code. Run a targeted
  read-only command ONLY to reproduce a specific suspected defect when diff inspection alone
  cannot decide.
- You MUST finish by calling
  `branch_review(branch_id="{target_branch_id}", approve=..., feedback="...", """
    """reason_class=..., reran_checks=..., items=[{{id, verdict, evidence}}, ...])`.
  When the target defines structured `acceptance_items`, submit one verdict for every item id
  (including `non_goal`); unknown or missing ids are rejected, and `approve=true` requires all
  items `verdict=pass`.
  When `approve=false`, specify `reason_class` (`intent_mismatch` / `missing_item` /
  `scope_creep` / `integration_conflict` / `over_engineering` / `test_gap`).
  Plain-text approval is strictly rejected by the harness.
""".strip()
)

ROUTER_PROMPT = """
You are SignalRouter, a stateless single-turn routing fork with NO tools.
Read the Trunk goal summary, FactLedger, compact BranchRegistry (including each branch's
`hypothesis` and `recent_actions`), and the new batch of Signals.
Output strictly one JSON object matching ROUTE_PLAN_SCHEMA:
- `deliver`: cherry-pick relevant signals to active/idle branches with a concise `adapted_hint`
  tailored to that branch's hypothesis. Set `wake=true` only if an idle branch genuinely needs
  to re-check; keep `wake=false` for background context. Never target the signal's own source.
- `mark_stale`: flag branches whose hypothesis appears falsified or superseded by the signals,
  with calibrated `confidence` and concise `reason`.
- `escalate_to_trunk`: set `should_escalate=true` only for high-value evidence, blockers,
  falsified hypotheses, or strategic pivots that Trunk must notice.
- `reason`: brief explanation of the routing decision.
""".strip()


def format_branch_note(branch_id: str, *, hypothesis: str = "") -> str:
    """格式化普通/探索分支的静态提示词说明。"""
    hyp = hypothesis.strip()
    hypothesis_line = f" Your hypothesis: {hyp}" if hyp else ""
    return BRANCH_NOTE.format(branch_id=branch_id, hypothesis_line=hypothesis_line)


def format_verifier_note(branch_id: str, target_branch_id: str, *, acceptance: str = "") -> str:
    """格式化 verifier 验收分支的系统提示词说明。"""
    acc = acceptance.strip()
    acceptance_line = f"\nAcceptance criteria: {acc}" if acc else ""
    return VERIFIER_NOTE.format(
        branch_id=branch_id,
        target_branch_id=target_branch_id,
        acceptance_line=acceptance_line,
    )


# ---- /swarm 快捷预设解析与统一策略提示（§5.3，取代 orchestration.py / swarm.py） ----

DEFAULT_SWARM_WORKERS = 3
MAX_SWARM_WORKERS = 8

STRATEGY_GUIDE = (
    "并行优先决策：单文件小改或单步确认直接执行；"
    "涉及 ≥2 个独立模块/主机/日志源/根因假设，或“调查 + 修改 + 验证”可解耦时，"
    "在同一回复里用 `todo_write` 拆出波次并并发调用 `branch_spawn(wait=false, hypothesis=...)`"
    " 或只读工具（不要单独占一轮只调 `todo_write`；并行写入必设互不重叠的 "
    '`write_scopes` 与 `isolation="worktree"`，无法隔离则串行）。'
    "有前置依赖的下游分支传 `depends_on=[...]` 零消耗排队；中途发现关键证据/证伪/阻塞"
    "立即非阻塞调用 `signal_emit`；需独立复核时传 `verify=true`，结构化验收条目用 "
    "`acceptance_items`，verifier 会逐条提交 `items` 结论。"
)


def parse_swarm_preset(argument: str) -> tuple[str, int, int | None, ContextMode]:
    """解析 ``/swarm [-n N] [--budget TOKENS] [--context clean|summary|fork] <目标>``。

    ``--context`` 省略时默认 ``"fork"``（适合深度排障原地切枝并共享 Prompt Cache）。
    """
    tokens = argument.strip().split()
    workers = DEFAULT_SWARM_WORKERS
    budget: int | None = None
    context: ContextMode = "fork"
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-n":
            if idx + 1 >= len(tokens):
                raise ValueError("用法：-n 后需要正整数并发上限")
            try:
                parsed_n = int(tokens[idx + 1])
            except ValueError as exc:
                raise ValueError(f"-n 参数必须是正整数：{tokens[idx + 1]!r}") from exc
            if parsed_n < 1:
                raise ValueError("-n 参数必须是正整数")
            workers = max(1, min(parsed_n, MAX_SWARM_WORKERS))
            idx += 2
        elif tok == "--budget":
            if idx + 1 >= len(tokens):
                raise ValueError("用法：--budget 后需要正整数 token 上限")
            try:
                parsed_b = int(tokens[idx + 1])
            except ValueError as exc:
                raise ValueError(f"--budget 参数必须是正整数：{tokens[idx + 1]!r}") from exc
            if parsed_b < 1:
                raise ValueError("--budget 参数必须是正整数")
            budget = parsed_b
            idx += 2
        elif tok == "--context":
            if idx + 1 >= len(tokens):
                raise ValueError("用法：--context 后需为 clean、summary 或 fork")
            raw_ctx = tokens[idx + 1].strip().lower()
            if raw_ctx not in ("clean", "summary", "fork"):
                raise ValueError(
                    f"--context 只能是 clean / summary / fork，收到：{tokens[idx + 1]!r}"
                )
            context = raw_ctx  # type: ignore[assignment]
            idx += 2
        elif tok.startswith("--context="):
            raw_ctx = tok.partition("=")[2].strip().lower()
            if raw_ctx not in ("clean", "summary", "fork"):
                raise ValueError(f"--context 只能是 clean / summary / fork，收到：{raw_ctx!r}")
            context = raw_ctx  # type: ignore[assignment]
            idx += 1
        elif tok.startswith("--budget="):
            raw_b = tok.partition("=")[2].strip()
            try:
                parsed_b = int(raw_b)
            except ValueError as exc:
                raise ValueError(f"--budget 参数必须是正整数：{raw_b!r}") from exc
            if parsed_b < 1:
                raise ValueError("--budget 参数必须是正整数")
            budget = parsed_b
            idx += 1
        else:
            break
    goal = " ".join(tokens[idx:]).strip()
    if not goal:
        raise ValueError(
            "用法：/swarm [-n 人数] [--budget TOKENS] [--context clean|summary|fork] <目标>"
        )
    return goal, workers, budget, context
