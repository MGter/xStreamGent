"""会话：对话历史、Token 累计，以及 JSONL 持久化与恢复。

每个会话是一个 JSONL 文件，一行一个事件：

- {"type": "meta", ...}      会话元信息（第一行）
- {"type": "message", ...}   一条对话消息（user / assistant / tool）
- {"type": "usage", ...}     一次模型调用的 Token 用量
- {"type": "compaction", ...} 上下文压缩检查点（摘要 + 替换掉的原始消息边界）
- {"type": "goal", ...}       长任务目标快照（/goal，最近一条生效）
- {"type": "goal/cleared", ...} 目标被清除
- {"type": "todos", ...}      任务清单快照（todo_write，最近一条生效）
- {"type": "approval/rule", "action": "add"|"remove", "rule": ...}  审批记忆
- {"type": "checkpoint", "index", "ref", "commit", "label"}  回合开始前的 git 检查点
- {"type": "session/model", ...} 会话显式指定的模型（null 表示回到全局默认）
- {"type": "session/fork", ...} 本会话从哪个会话的第几条消息处分支而来（仅审计）
- {"type": "subagent/started" | "subagent/completed", ...} 子代理派发审计与用量

只追加、不覆盖。加载时按顺序重放事件，就能恢复消息列表和累计用量。
压缩不删除原始消息事件：重放时用最新的检查点摘要替换边界之前的消息，
日志里仍保留完整原文。
"""

from __future__ import annotations

import contextlib
import json  # 序列化/解析 JSONL 的每一行
import re  # 校验会话 id 的格式
import secrets  # 生成随机的会话 id 后缀
from dataclasses import dataclass, field  # 定义数据类
from datetime import datetime  # 创建时间戳
from pathlib import Path  # 文件路径
from typing import TYPE_CHECKING, Any, cast  # Any=任意类型；cast=类型检查器断言

from xsgent.agent.goal import (
    GoalState,
    GoalStatus,
    Verdict,
    new_goal,
    updated_goal,
    validate_token_budget,
)
from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
)
from xsgent.agent.todo import TodoItem, parse_todos, todos_to_dicts
from xsgent.config import (
    DEFAULT_AGENT_NAME,
    DEFAULT_USER_NAME,
    normalize_display_name,
    normalize_model_name,
    xsgent_home,
)
from xsgent.llm import TokenUsage  # Token 用量数据结构

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam


class SessionError(Exception):
    """会话不存在、文件损坏或 id 不合法。"""


# 会话 id 只允许字母、数字、下划线和连字符，防止被当作路径拼进文件路径
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# 自动生成的会话标题最长保留多少个字符
MAX_SESSION_TITLE_CHARS = 30


def _now_iso() -> str:
    """当前本地时间的 ISO 字符串，带时区偏移。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_sessions_dir() -> Path:
    """默认会话目录：~/.xsgent/sessions。"""
    return xsgent_home() / "sessions"


def _new_session_id() -> str:
    """生成一个便于人读、又不重复的会话 id，例如 20261220-141530-a1b2c3。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")  # 本地时间，精确到秒
    return f"{stamp}-{secrets.token_hex(3)}"  # 再加 6 位随机十六进制


# 压缩检查点消息的固定标记：重放、标题兜底等逻辑靠它识别合成摘要消息
CHECKPOINT_PREFIX = "<conversation_checkpoint>\n"
CHECKPOINT_SUFFIX = "\n</conversation_checkpoint>"


def checkpoint_message(summary: str) -> ChatCompletionMessageParam:
    """把摘要包成一条合成 user 消息，放在压缩后的历史最前面。"""
    content = (
        f"{CHECKPOINT_PREFIX}"
        "Earlier conversation was compacted into this handoff summary. "
        "Continue the task from it; the original messages are omitted from this request.\n\n"
        f"<summary>\n{summary.strip()}\n</summary>"
        f"{CHECKPOINT_SUFFIX}"
    )
    return cast("ChatCompletionMessageParam", {"role": "user", "content": content})


def is_checkpoint_message(message: ChatCompletionMessageParam) -> bool:
    """判断一条消息是不是压缩生成的检查点摘要。"""
    content = message.get("content")
    return isinstance(content, str) and content.startswith(CHECKPOINT_PREFIX)


def normalize_session_title(value: str) -> str:
    """把会话标题压成单行并限制长度；空标题抛 ValueError。"""
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError("会话标题不能为空")
    if len(cleaned) > MAX_SESSION_TITLE_CHARS:
        cleaned = cleaned[: MAX_SESSION_TITLE_CHARS - 1].rstrip() + "…"
    return cleaned


@dataclass
class Session:
    """一个会话：消息历史 + 累计用量 + 持久化位置。"""

    id: str  # 会话 id，也是文件名主干
    created_at: str  # 创建时间（ISO 格式字符串）
    cwd: str  # 创建时的工作目录，仅用于展示
    remote: str | None = None  # 工作区所在的远端机器（ssh://user@host）；本机为 None
    title: str | None = None  # 自动生成的可读标题（首次对话后写入）
    archived: bool = False  # 归档后默认不出现在活动会话列表
    # 对话历史（不含 system）
    messages: list[ChatCompletionMessageParam] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)  # 整个会话累计的 Token 用量
    permission: PermissionState = field(default_factory=PermissionState)  # 当前有效权限状态
    goal: GoalState | None = None  # 当前长任务目标（/goal），没有时为 None
    todos: list[TodoItem] = field(default_factory=list)  # 任务清单（todo_write）
    # 审批记忆：“本会话始终允许”的规则（工具 / 命令前缀 / 升权目标），见 approval_rule_for
    approval_rules: list[str] = field(default_factory=list)
    # git 检查点（H9）：每个用户回合开始前的工作区快照，dict(index, ref, commit, label, at)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    # 效率统计（/stats，见 agent/stats.py）：只在内存，随进程结束
    stats: Any = field(default=None, repr=False, compare=False)
    # 最近一次 /swarm 的运行时（任务板 + 成员），供 /swarm board 查看；只在内存
    swarm: Any = field(default=None, repr=False, compare=False)
    user_name: str = DEFAULT_USER_NAME  # 用户的显示名称
    agent_name: str = DEFAULT_AGENT_NAME  # 助手的显示名称
    # 子会话元信息：根会话的 parent_id/root_id 为 None、depth=0
    parent_id: str | None = None  # 直接父会话 id
    root_id: str | None = None  # 所属委派树的根会话 id
    depth: int = 0  # 在委派树中的深度（根为 0）
    label: str | None = None  # 子代理展示/审计标签，例如 subagent-1
    # 本会话显式指定的模型；None 表示使用全局默认模型（配置里的 model）
    model: str | None = None
    # 本会话派生的子代理累计用量（从 subagent/completed 事件重放）
    subagent_usage: TokenUsage = field(default_factory=TokenUsage)
    # 委派树共享的最新状态。只在内存更新阶段，不把高频进度写入日志。
    subagents: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    # 委派树共享的子会话对象（child_id -> Session），供 TUI 实时查看子代理内部调用；只在内存
    subagent_sessions: dict[str, Session] = field(default_factory=dict, repr=False, compare=False)
    # 压缩状态：逻辑消息 = [检查点摘要] + 原始消息[boundary:]，原始日志不删除
    raw_message_count: int = field(default=0, repr=False, compare=False)
    compaction_boundary: int = field(default=0, repr=False, compare=False)
    compaction_summary: str | None = field(default=None, repr=False, compare=False)
    compaction_count: int = 0  # 压缩发生次数（仅展示/审计）
    # 负责落盘的仓库；None 表示只放内存（单元测试用）
    store: SessionStore | None = field(default=None, repr=False, compare=False)
    path: Path | None = field(default=None, repr=False, compare=False)  # 会话文件路径

    def __post_init__(self) -> None:
        # 直接带 messages 构造的会话（测试/外部）把现有消息都当成原始消息
        if self.raw_message_count == 0 and self.messages and self.compaction_summary is None:
            self.raw_message_count = len(self.messages)

    @property
    def updated_at(self) -> str:
        """会话文件最后修改时间（本地 ISO 时间）；没有落盘时退回创建时间。"""
        if self.path is None:
            return self.created_at
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return self.created_at
        return datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")

    def append_message(self, message: ChatCompletionMessageParam) -> None:
        """追加一条消息到内存，并立即写入会话文件（如果有 store）。"""
        self.messages.append(message)  # 内存里的历史
        self.raw_message_count += 1  # 检查点消息不经过这里，这里只记原始消息
        if self.store is not None:  # 没有 store 的会话（单元测试用）只留在内存
            self.store.append_event(self.id, {"type": "message", "message": message})

    def set_compaction(
        self,
        summary: str,
        boundary: int,
        *,
        trigger: str,
        replaced_messages: int,
        instruction: str | None = None,
    ) -> None:
        """记录一次上下文压缩：前 boundary 条原始消息被 summary 替换。

        原始消息仍保留在 JSONL 中；内存里的 messages 变为“检查点摘要 + 保留的
        原始消息尾部”。boundary 必须位于 [当前边界, 原始消息总数] 内。
        """
        cleaned = summary.strip()
        if not cleaned:
            raise ValueError("压缩摘要不能为空")
        if isinstance(boundary, bool) or not isinstance(boundary, int):
            raise ValueError("压缩边界必须是整数")
        if boundary < self.compaction_boundary or boundary > self.raw_message_count:
            raise ValueError(
                f"压缩边界不合法：{boundary} 不在 "
                f"[{self.compaction_boundary}, {self.raw_message_count}] 内"
            )
        if trigger not in ("manual", "auto"):
            raise ValueError(f"压缩触发方式不合法：{trigger!r}")

        event: dict[str, Any] = {
            "type": "compaction",
            "summary": cleaned,
            "boundary": boundary,
            "replaced_messages": replaced_messages,
            "trigger": trigger,
        }
        if instruction:
            event["instruction"] = instruction
        self.append_audit_event(event)

        tail_count = self.raw_message_count - boundary
        kept = self.messages[-tail_count:] if tail_count else []
        self.messages = [checkpoint_message(cleaned), *kept]
        self.compaction_boundary = boundary
        self.compaction_summary = cleaned
        self.compaction_count += 1

    def record_usage(self, usage: TokenUsage) -> None:
        """累加一次模型调用的用量，并写入一条 usage 事件。"""
        self.usage = self.usage + usage  # 使用 TokenUsage.__add__ 得到新对象
        if self.store is not None:
            self.store.append_event(
                self.id,
                {
                    "type": "usage",
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "total_tokens": usage.total_tokens,
                    "cached_tokens": usage.cached_tokens,
                    "reasoning_tokens": usage.reasoning_tokens,
                },
            )

    def append_audit_event(self, event: dict[str, Any]) -> None:
        """追加一条只用于审计的事件（带时间戳），不进入模型 transcript。"""
        payload = dict(event)
        payload.setdefault("at", _now_iso())
        if self.store is not None:
            self.store.append_event(self.id, payload)

    def set_todos(self, todos: list[TodoItem]) -> None:
        """整表覆盖任务清单并写入 todos 事件。"""
        self.append_audit_event({"type": "todos", "todos": todos_to_dicts(todos)})
        self.todos = list(todos)

    def record_checkpoint(self, *, index: int, ref: str, commit: str, label: str) -> None:
        """记一个检查点并写入 checkpoint 事件。"""
        event = {
            "type": "checkpoint",
            "index": index,
            "ref": ref,
            "commit": commit,
            "label": label,
            "at": _now_iso(),
        }
        self.append_audit_event(event)
        self.checkpoints.append({k: v for k, v in event.items() if k != "type"})

    def add_approval_rule(self, rule: str) -> None:
        """记住一条“本会话始终允许”规则并写入 approval/rule 事件。"""
        if rule in self.approval_rules:
            return
        self.append_audit_event({"type": "approval/rule", "action": "add", "rule": rule})
        self.approval_rules.append(rule)

    def remove_approval_rules(self, rules: list[str]) -> list[str]:
        """撤销若干规则，返回实际撤销的。"""
        removed: list[str] = []
        for rule in rules:
            if rule in self.approval_rules:
                self.append_audit_event({"type": "approval/rule", "action": "remove", "rule": rule})
                self.approval_rules.remove(rule)
                removed.append(rule)
        return removed

    def set_model(self, model: str | None) -> bool:
        """设置或清除本会话的模型覆盖并追加 session/model 事件；无变化返回 False。

        model 为 None 表示清除覆盖、回到全局默认模型；否则必须是合法模型名。
        """
        new_model = None if model is None else normalize_model_name(model, "模型名")
        if new_model == self.model:
            return False
        self.append_audit_event({"type": "session/model", "model": new_model})
        self.model = new_model
        return True

    def record_subagent_started(
        self,
        *,
        child_id: str,
        label: str,
        description: str,
        model: str | None = None,
    ) -> None:
        """记录一次子代理派发的开始（审计事件，不进入模型上下文）。"""
        event: dict[str, Any] = {
            "type": "subagent/started",
            "child_id": child_id,
            "label": label,
            "description": description,
        }
        if model:
            event["model"] = model
        self.append_audit_event(event)
        self.subagents[child_id] = {**event, "status": "running"}

    def record_subagent_result(
        self,
        *,
        child_id: str,
        label: str,
        description: str,
        status: str,
        usage: TokenUsage,
        summary: str | None = None,
        error: str | None = None,
        model: str | None = None,
    ) -> None:
        """记录一次子代理结束：状态、子会话用量与摘要，并累计到子代理用量。"""
        event: dict[str, Any] = {
            "type": "subagent/completed",
            "child_id": child_id,
            "label": label,
            "description": description,
            "status": status,
            "usage": {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
            },
        }
        if model:
            event["model"] = model
        if summary:
            event["summary"] = summary
        if error:
            event["error"] = error
        self.append_audit_event(event)
        self.subagents[child_id] = event
        self.subagent_usage = self.subagent_usage + usage

    def set_permission_state(self, new_state: PermissionState) -> bool:
        """把两条轴更新到 new_state，追加事件；状态没变化时返回 False。

        追加顺序：先写实际变化的轴事件，再写 preset 审计事件。重放只认轴事件，
        所以即使两条写入之间崩溃，文件里的有效状态也已经是完整的新轴。
        """
        current = self.permission
        if new_state == current:
            return False

        timestamp = _now_iso()
        events: list[dict[str, Any]] = []
        if new_state.sandbox is not current.sandbox:
            events.append(
                {"type": "sandbox/mode", "mode": new_state.sandbox.value, "at": timestamp}
            )
        if new_state.approval is not current.approval:
            events.append(
                {
                    "type": "approval/policy",
                    "policy": new_state.approval.value,
                    "at": timestamp,
                }
            )
        new_preset = new_state.preset_name
        if new_preset != "custom" and new_preset != current.preset_name:
            events.append({"type": "permission/preset", "preset": new_preset, "at": timestamp})

        if self.store is not None:
            for event in events:
                self.store.append_event(self.id, event)
        self.permission = new_state
        return True

    def set_permission(self, preset_name: str) -> bool:
        """按预设名切换权限；未知预设名抛 ValueError。"""
        return self.set_permission_state(PermissionState.from_preset(preset_name))

    def set_title(self, title: str) -> bool:
        """设置会话标题并写入 session/title 事件；没有变化返回 False。"""
        normalized = normalize_session_title(title)
        if self.title == normalized:
            return False
        self.append_audit_event({"type": "session/title", "title": normalized})
        self.title = normalized
        return True

    def set_archived(self, archived: bool = True) -> bool:
        if self.archived == archived:
            return False
        self.append_audit_event({"type": "session/archive", "archived": archived})
        self.archived = archived
        return True

    @property
    def goal_tokens_used(self) -> int:
        """当前目标已用的会话 Token（没有目标时为 0）。"""
        if self.goal is None:
            return 0
        return self.goal.tokens_used(self.usage.total_tokens)

    def _write_goal(self, goal: GoalState) -> None:
        """把一份完整目标快照追加为 goal 事件（最近一条生效）。"""
        self.append_audit_event({"type": "goal", "goal": goal.to_dict()})
        self.goal = goal

    def _require_goal(self) -> GoalState:
        if self.goal is None:
            raise ValueError("当前会话没有目标")
        return self.goal

    def set_goal(
        self,
        objective: str,
        *,
        token_budget: int | None = None,
        check_command: str | None = None,
    ) -> GoalState:
        """新建或替换目标：重置轮数与用量基线，状态为 active。"""
        goal = new_goal(
            objective,
            token_budget=token_budget,
            usage_baseline=self.usage.total_tokens,
            check_command=check_command,
        )
        self._write_goal(goal)
        return goal

    def set_goal_status(self, status: GoalStatus, *, reason: str | None = None) -> GoalState:
        """修改目标状态并写快照；没有目标时抛 ValueError。"""
        goal = self._require_goal()
        changes: dict[str, Any] = {"status": status}
        if reason is not None:
            changes["last_reason"] = reason
        updated = updated_goal(goal, **changes)
        self._write_goal(updated)
        return updated

    def record_goal_evaluation(
        self,
        verdict: Verdict,
        reason: str,
        *,
        status: GoalStatus | None = None,
    ) -> GoalState:
        """记录一次评估结果：轮数 +1，写入裁决与理由，可同时迁移状态。"""
        goal = self._require_goal()
        changes: dict[str, Any] = {
            "rounds": goal.rounds + 1,
            "last_verdict": verdict,
            "last_reason": reason,
        }
        if status is not None:
            changes["status"] = status
        updated = updated_goal(goal, **changes)
        self._write_goal(updated)
        return updated

    def set_goal_budget(self, token_budget: int) -> GoalState:
        """设置目标 token 预算；active 目标已用超预算时立即转为 budget_limited。"""
        validate_token_budget(token_budget)
        goal = self._require_goal()
        status = goal.status
        if status in (GoalStatus.ACTIVE, GoalStatus.PAUSED) and (
            self.goal_tokens_used >= token_budget
        ):
            status = GoalStatus.BUDGET_LIMITED
        updated = updated_goal(goal, token_budget=token_budget, status=status)
        self._write_goal(updated)
        return updated

    def clear_goal(self) -> bool:
        """清除当前目标并追加 goal/cleared 事件；没有目标时返回 False。"""
        goal = self.goal
        if goal is None:
            return False
        self.append_audit_event({"type": "goal/cleared", "goal_id": goal.goal_id})
        self.goal = None
        return True

    def set_names(
        self,
        *,
        user_name: str | None = None,
        agent_name: str | None = None,
    ) -> bool:
        """更新聊天双方的显示名称并追加 identity 事件；没有变化返回 False。"""
        new_user = (
            self.user_name if user_name is None else normalize_display_name(user_name, "用户名称")
        )
        new_agent = (
            self.agent_name
            if agent_name is None
            else normalize_display_name(agent_name, "助手名称")
        )
        if new_user == self.user_name and new_agent == self.agent_name:
            return False

        timestamp = _now_iso()
        events: list[dict[str, Any]] = []
        if new_user != self.user_name:
            events.append({"type": "identity/user", "name": new_user, "at": timestamp})
        if new_agent != self.agent_name:
            events.append({"type": "identity/agent", "name": new_agent, "at": timestamp})
        if self.store is not None:
            for event in events:
                self.store.append_event(self.id, event)
        self.user_name = new_user
        self.agent_name = new_agent
        return True


@dataclass(frozen=True)
class SessionSummary:
    """会话列表用的一行摘要，不包含完整消息。"""

    id: str
    title: str | None
    created_at: str
    updated_at: str
    cwd: str
    message_count: int
    usage: TokenUsage
    modified_at: float  # 会话文件的最后修改时间（Unix 时间戳），用于排序和 --continue
    archived: bool = False
    remote: str | None = None  # 工作区所在的远端机器（ssh://user@host）；本机为 None

    @property
    def workspace_key(self) -> str:
        """区分工作区的键：本机为规范路径，远端带上机器（路径同名也不混在一起）。"""
        if self.remote is not None:
            return f"{self.remote}{self.cwd}"
        return str(Path(self.cwd).resolve())


class SessionStore:
    """会话文件的读写入口。所有会话都放在同一个目录下。"""

    def __init__(self, directory: Path | None = None) -> None:
        # 不传目录就用默认目录；测试可以传临时目录
        self.directory = directory if directory is not None else default_sessions_dir()

    def path_for(self, session_id: str) -> Path:
        """根据会话 id 算文件路径，并拒绝不合法的 id（防止路径穿越）。"""
        if not SESSION_ID_PATTERN.fullmatch(session_id):
            raise SessionError(f"会话 id 不合法：{session_id!r}")
        return self.directory / f"{session_id}.jsonl"

    def append_event(self, session_id: str, event: dict[str, Any]) -> None:
        """把一个事件作为一行 JSON 追加到会话文件末尾。"""
        path = self.path_for(session_id)
        line = json.dumps(event, ensure_ascii=False)  # 中文不转义，方便直接看文件
        try:
            path.parent.mkdir(parents=True, exist_ok=True)  # 目录不存在就创建
            # with 结束自动关闭；追加模式 "a" 不会覆盖已有内容
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            raise SessionError(f"无法写入会话文件 {path}：{exc}") from exc

    def create(
        self,
        cwd: Path,
        *,
        parent_id: str | None = None,
        root_id: str | None = None,
        depth: int = 0,
        label: str | None = None,
        remote: str | None = None,
    ) -> Session:
        """创建一个新会话，写入 meta 行，返回 Session 对象。

        传入 parent_id 时创建子会话：meta 额外记录 parent_id / root_id / depth / label。
        """
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionError(f"无法创建会话目录 {self.directory}：{exc}") from exc
        session_id = _new_session_id()
        while self.path_for(session_id).exists():  # 极小概率撞 id，重新生成
            session_id = _new_session_id()
        # 本地时区的 ISO 时间，带时区偏移
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        path = self.path_for(session_id)
        session = Session(
            id=session_id,
            created_at=created_at,
            cwd=str(cwd),
            remote=remote,
            store=self,
            path=path,
            parent_id=parent_id,
            root_id=root_id,
            depth=depth,
            label=label,
        )
        meta_event: dict[str, Any] = {
            "type": "meta",
            "version": 1,  # 文件格式版本，方便以后升级
            "id": session_id,
            "created_at": created_at,
            "cwd": str(cwd),
        }
        if remote is not None:
            meta_event["remote"] = remote
        if parent_id is not None:
            meta_event["parent_id"] = parent_id
            meta_event["root_id"] = root_id if root_id is not None else parent_id
            meta_event["depth"] = depth
            if label is not None:
                meta_event["label"] = label
        self.append_event(session_id, meta_event)
        return session

    def list_sessions(self, *, include_archived: bool = False) -> list[SessionSummary]:
        """列出所有能读取的会话，按最近使用时间倒序；损坏的文件跳过。"""
        if not self.directory.is_dir():
            return []
        summaries: list[SessionSummary] = []
        for path in self.directory.glob("*.jsonl"):
            try:
                session = self.load(path.stem)
                modified_at = path.stat().st_mtime
                updated_at = (
                    datetime.fromtimestamp(modified_at).astimezone().isoformat(timespec="seconds")
                )
            except (SessionError, OSError):
                continue  # 单个文件损坏不应该让整个列表失败
            if session.parent_id is not None:
                continue  # 子代理会话不出现在会话列表/继续最近会话的候选里
            if session.archived and not include_archived:
                continue
            summaries.append(
                SessionSummary(
                    id=session.id,
                    title=session.title,
                    created_at=session.created_at,
                    updated_at=updated_at,
                    cwd=session.cwd,
                    message_count=len(session.messages),
                    usage=session.usage,
                    modified_at=modified_at,
                    archived=session.archived,
                    remote=session.remote,
                )
            )
        summaries.sort(key=lambda summary: summary.modified_at, reverse=True)
        return summaries

    def list_ids(self) -> list[str]:
        """只列会话 id（按最近使用时间倒序）：只读目录项，不解析 JSONL 内容。"""
        if not self.directory.is_dir():
            return []
        entries: list[tuple[float, str]] = []
        for path in self.directory.glob("*.jsonl"):
            if not SESSION_ID_PATTERN.fullmatch(path.stem):
                continue  # 非法文件名不参与补全
            try:
                modified_at = path.stat().st_mtime
            except OSError:
                continue
            entries.append((modified_at, path.stem))
        entries.sort(reverse=True)  # 修改时间新的在前，id 作为同时间的稳定次序
        return [session_id for _, session_id in entries]

    def latest(self, cwd: Path | None = None, *, remote: str | None = None) -> SessionSummary:
        """找最近使用的会话；给了 cwd 就只找创建时机器与工作目录都相同的会话。"""
        summaries = self.list_sessions()
        if cwd is not None:
            wanted = f"{remote}{cwd}" if remote is not None else str(cwd.resolve())
            summaries = [summary for summary in summaries if summary.workspace_key == wanted]
        if not summaries:
            where = f"（工作目录 {cwd}）" if cwd is not None else ""
            raise SessionError(f"没有可恢复的会话{where}")
        return summaries[0]

    def load(self, session_id: str) -> Session:
        """从 JSONL 文件恢复会话；文件不存在或内容损坏时抛 SessionError。"""
        path = self.path_for(session_id)
        if not path.is_file():
            raise SessionError(f"会话不存在：{session_id}")

        meta: dict[str, Any] | None = None  # 第一条 meta 事件
        raw_messages: list[ChatCompletionMessageParam] = []  # 重放出来的全部原始消息
        usage = TokenUsage()  # 重放出来的累计用量
        permission = PermissionState()  # 重放出来的权限状态（默认 workspace-write + ask）
        user_name = DEFAULT_USER_NAME
        agent_name = DEFAULT_AGENT_NAME
        title: str | None = None
        archived = False
        compaction_boundary = 0
        compaction_summary: str | None = None
        compaction_count = 0
        goal: GoalState | None = None  # 重放出来的目标状态（最后一个 goal 快照生效）
        todos: list[TodoItem] = []  # 重放出来的任务清单（最后一个 todos 快照生效）
        approval_rules: list[str] = []  # 重放出来的审批记忆
        checkpoints: list[dict[str, Any]] = []  # 重放出来的 git 检查点
        parent_id: str | None = None
        root_id: str | None = None
        depth = 0
        label: str | None = None
        model: str | None = None  # 重放出来的会话模型覆盖（None = 全局默认）
        subagent_usage = TokenUsage()  # 子代理累计用量
        subagents: dict[str, dict[str, Any]] = {}

        try:
            with path.open("r", encoding="utf-8") as fh:
                for line_no, raw_line in enumerate(fh, start=1):
                    line = raw_line.strip()
                    if not line:  # 跳过空行
                        continue
                    try:
                        event = json.loads(line)  # 一行 → 一个 dict
                    except json.JSONDecodeError as exc:
                        raise SessionError(
                            f"会话文件损坏：{path} 第 {line_no} 行不是合法 JSON"
                        ) from exc
                    if not isinstance(event, dict) or "type" not in event:
                        raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行缺少 type")
                    kind = event.get("type")
                    if kind == "meta":
                        meta = event
                    elif kind == "message":
                        message = event.get("message")
                        if not isinstance(message, dict) or "role" not in message:
                            raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行消息格式不对")
                        # 运行时就是 OpenAI 的消息字典，类型检查器需要 cast
                        raw_messages.append(cast("ChatCompletionMessageParam", message))
                    elif kind == "compaction":
                        raw_summary = event.get("summary")
                        raw_boundary = event.get("boundary")
                        trigger = event.get("trigger")
                        if not isinstance(raw_summary, str) or not raw_summary.strip():
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行压缩摘要不合法"
                            )
                        if (
                            isinstance(raw_boundary, bool)
                            or not isinstance(raw_boundary, int)
                            or raw_boundary < compaction_boundary
                            or raw_boundary > len(raw_messages)
                        ):
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行压缩边界不合法"
                            )
                        if trigger not in ("manual", "auto"):
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行压缩触发方式不合法"
                            )
                        compaction_summary = raw_summary.strip()
                        compaction_boundary = raw_boundary
                        compaction_count += 1
                    elif kind == "usage":
                        try:
                            usage = usage + TokenUsage(
                                prompt_tokens=int(event.get("prompt_tokens", 0)),
                                completion_tokens=int(event.get("completion_tokens", 0)),
                                total_tokens=int(event.get("total_tokens", 0)),
                                cached_tokens=int(event.get("cached_tokens", 0)),
                                reasoning_tokens=int(event.get("reasoning_tokens", 0)),
                            )
                        except (TypeError, ValueError) as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行用量格式不对"
                            ) from exc
                    elif kind == "sandbox/mode":
                        try:
                            sandbox = SandboxMode(event.get("mode"))
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行沙箱模式不合法"
                            ) from exc
                        permission = PermissionState(sandbox=sandbox, approval=permission.approval)
                    elif kind == "approval/policy":
                        try:
                            policy = ApprovalPolicy(event.get("policy"))
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行审批策略不合法"
                            ) from exc
                        permission = PermissionState(sandbox=permission.sandbox, approval=policy)
                    elif kind == "permission/preset":
                        preset_name = event.get("preset")
                        if not isinstance(preset_name, str):
                            raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行预设名不合法")
                        try:
                            PermissionState.from_preset(preset_name)
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行预设名不合法"
                            ) from exc
                        # preset 事件只做审计，不参与投影（有效预设由两条轴推导）
                    elif kind in ("identity/user", "identity/agent"):
                        raw_name = event.get("name")
                        if not isinstance(raw_name, str):
                            raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行名称不合法")
                        try:
                            name = normalize_display_name(raw_name, "名称")
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行名称不合法"
                            ) from exc
                        if kind == "identity/user":
                            user_name = name
                        else:
                            agent_name = name
                    elif kind == "session/archive":
                        archived = bool(event.get("archived", True))
                    elif kind == "session/title":
                        raw_title = event.get("title")
                        if not isinstance(raw_title, str):
                            raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行标题不合法")
                        try:
                            title = normalize_session_title(raw_title)
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行标题不合法"
                            ) from exc
                    elif kind == "goal":
                        try:
                            goal = GoalState.from_dict(event.get("goal"))
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行目标不合法：{exc}"
                            ) from exc
                    elif kind == "goal/cleared":
                        goal = None
                    elif kind == "todos":
                        try:
                            todos = parse_todos(event.get("todos"))
                        except ValueError as exc:
                            raise SessionError(
                                f"会话文件损坏：{path} 第 {line_no} 行任务清单不合法"
                            ) from exc
                    elif kind == "checkpoint":
                        if isinstance(event.get("commit"), str):
                            checkpoints.append({k: v for k, v in event.items() if k != "type"})
                    elif kind == "approval/rule":
                        rule = event.get("rule")
                        if isinstance(rule, str) and rule:
                            if event.get("action") == "remove":
                                if rule in approval_rules:
                                    approval_rules.remove(rule)
                            elif rule not in approval_rules:
                                approval_rules.append(rule)
                    elif kind == "session/model":
                        raw_model = event.get("model")
                        if raw_model is None:
                            model = None
                        elif isinstance(raw_model, str):
                            try:
                                model = normalize_model_name(raw_model, "模型名")
                            except ValueError as exc:
                                raise SessionError(
                                    f"会话文件损坏：{path} 第 {line_no} 行模型名不合法"
                                ) from exc
                        else:
                            raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行模型名不合法")
                    elif kind == "subagent/started":
                        if isinstance(event.get("child_id"), str):
                            subagents[event["child_id"]] = {**event, "status": "unknown"}
                    elif kind == "subagent/completed":
                        if isinstance(event.get("child_id"), str):
                            subagents[event["child_id"]] = event
                        raw_usage = event.get("usage")
                        if isinstance(raw_usage, dict):
                            try:
                                subagent_usage = subagent_usage + TokenUsage(
                                    prompt_tokens=int(raw_usage.get("prompt_tokens", 0)),
                                    completion_tokens=int(raw_usage.get("completion_tokens", 0)),
                                    total_tokens=int(raw_usage.get("total_tokens", 0)),
                                )
                            except (TypeError, ValueError) as exc:
                                raise SessionError(
                                    f"会话文件损坏：{path} 第 {line_no} 行子代理用量格式不对"
                                ) from exc
                    # 其他未知事件类型留给未来版本，先忽略
        except OSError as exc:
            raise SessionError(f"无法读取会话文件 {path}：{exc}") from exc

        if meta is None:
            raise SessionError(f"会话文件缺少 meta 记录：{path}")
        created_at = meta.get("created_at")
        cwd = meta.get("cwd")
        if not isinstance(created_at, str) or not isinstance(cwd, str):
            raise SessionError(f"会话文件 meta 记录不完整：{path}")
        remote = meta.get("remote")
        if remote is not None and not isinstance(remote, str):
            raise SessionError(f"会话文件 meta 记录的 remote 不合法：{path}")
        raw_parent = meta.get("parent_id")
        if raw_parent is not None:
            if not isinstance(raw_parent, str) or not SESSION_ID_PATTERN.fullmatch(raw_parent):
                raise SessionError(f"会话文件 meta 记录的 parent_id 不合法：{path}")
            parent_id = raw_parent
            raw_root = meta.get("root_id", raw_parent)
            if not isinstance(raw_root, str) or not SESSION_ID_PATTERN.fullmatch(raw_root):
                raise SessionError(f"会话文件 meta 记录的 root_id 不合法：{path}")
            root_id = raw_root
            raw_depth = meta.get("depth", 1)
            if isinstance(raw_depth, bool) or not isinstance(raw_depth, int) or raw_depth < 1:
                raise SessionError(f"会话文件 meta 记录的 depth 不合法：{path}")
            depth = raw_depth
            raw_label = meta.get("label")
            if raw_label is not None:
                if not isinstance(raw_label, str) or not raw_label.strip():
                    raise SessionError(f"会话文件 meta 记录的 label 不合法：{path}")
                label = raw_label.strip()

        raw_count = len(raw_messages)
        if compaction_summary is not None:
            # 最新的压缩检查点替换边界之前的原始消息，之后的原始消息原样保留
            messages = [
                checkpoint_message(compaction_summary),
                *raw_messages[compaction_boundary:],
            ]
        else:
            messages = raw_messages

        return Session(
            id=session_id,
            created_at=created_at,
            cwd=cwd,
            remote=remote,
            title=title,
            archived=archived,
            messages=messages,
            usage=usage,
            permission=permission,
            goal=goal,
            todos=todos,
            approval_rules=approval_rules,
            checkpoints=checkpoints,
            user_name=user_name,
            agent_name=agent_name,
            parent_id=parent_id,
            root_id=root_id,
            depth=depth,
            label=label,
            model=model,
            subagent_usage=subagent_usage,
            subagents=subagents,
            raw_message_count=raw_count,
            compaction_boundary=compaction_boundary,
            compaction_summary=compaction_summary,
            compaction_count=compaction_count,
            store=self,
            path=path,
        )


def create_child_session(parent: Session, *, label: str | None = None) -> Session:
    """创建挂在 parent 下的子会话（独立 JSONL；父没有 store 时只留在内存）。

    子会话继承父会话的工作目录与委派树信息，depth = 父 depth + 1；
    子会话没有目标（/goal 不继承），也不继承父会话的对话历史。
    """
    root_id = parent.root_id if parent.root_id is not None else parent.id
    depth = parent.depth + 1
    if parent.store is not None:
        child = parent.store.create(
            Path(parent.cwd),
            parent_id=parent.id,
            root_id=root_id,
            depth=depth,
            label=label,
            remote=parent.remote,
        )
    else:
        child = Session(
            id=f"{parent.id}-sub-{secrets.token_hex(3)}",
            created_at=_now_iso(),
            cwd=parent.cwd,
            remote=parent.remote,
            parent_id=parent.id,
            root_id=root_id,
            depth=depth,
            label=label,
        )
    # 继承父级当前权限快照（只相同、不更宽）；非默认状态会写入子会话事件
    child.set_permission_state(parent.permission)
    child.subagents = parent.subagents
    child.subagent_sessions = parent.subagent_sessions
    child.set_names(user_name=parent.user_name, agent_name=parent.agent_name)
    return child


def fork_cut(messages: list[ChatCompletionMessageParam], index: int) -> int:
    """在第 index 条消息处分支时应保留的消息数：带上紧随其后的工具结果。

    助手消息发起的工具调用要和对应的 tool 消息成对出现，否则模型接口会拒绝；
    所以分支点落在助手消息上时，继续吞掉后面连续的 tool 消息。
    """
    if not 0 <= index < len(messages):
        raise ValueError(f"分支位置越界：{index}")
    cut = index + 1
    while cut < len(messages) and cast(dict[str, Any], messages[cut]).get("role") == "tool":
        cut += 1
    return cut


def _paired_history(messages: list[ChatCompletionMessageParam]) -> list[ChatCompletionMessageParam]:
    """去掉没有拿到结果的工具调用（例如回合还在跑时分支），保证历史能直接发给模型。"""
    answered = {
        str(cast(dict[str, Any], message).get("tool_call_id", ""))
        for message in messages
        if cast(dict[str, Any], message).get("role") == "tool"
    }
    cleaned: list[ChatCompletionMessageParam] = []
    for message in messages:
        data = cast(dict[str, Any], message)
        calls = data.get("tool_calls")
        if data.get("role") == "assistant" and calls:
            kept = [call for call in calls if str(call.get("id", "")) in answered]
            if len(kept) != len(calls):
                data = {key: value for key, value in data.items() if key != "tool_calls"}
                if kept:
                    data["tool_calls"] = kept
                if not kept and not data.get("content"):
                    continue
                message = cast("ChatCompletionMessageParam", data)
        cleaned.append(message)
    return cleaned


def fork_session(source: Session, upto: int, *, cwd: Path | None = None) -> Session:
    """从 source 的前 upto 条（逻辑）消息分出一个独立的新会话。

    新会话复制这些消息（压缩过的会话连同检查点摘要一起复制）、显示名称、模型与
    权限状态；之后两边各自继续，互不影响。meta 里记录 forked_from 方便追溯。
    """
    if not 0 <= upto <= len(source.messages):
        raise ValueError(f"分支位置越界：{upto}")
    history = _paired_history(list(source.messages[:upto]))
    workdir = cwd if cwd is not None else Path(source.cwd)
    if source.store is not None:
        fork = source.store.create(workdir, remote=source.remote)
        source.store.append_event(
            fork.id, {"type": "session/fork", "from": source.id, "messages": upto}
        )
    else:
        fork = Session(
            id=_new_session_id(), created_at=_now_iso(), cwd=str(workdir), remote=source.remote
        )
    fork.set_names(user_name=source.user_name, agent_name=source.agent_name)
    fork.set_permission_state(source.permission)
    if source.model is not None:
        fork.set_model(source.model)
    for message in history:
        fork.append_message(message)
    base = source.title or source.id
    with contextlib.suppress(SessionError, ValueError):
        fork.set_title(f"⑂ {base}")
    return fork
