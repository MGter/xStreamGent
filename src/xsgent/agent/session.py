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
import functools
import hashlib
import json  # 序列化/解析 JSONL 的每一行
import os  # 原子追加写与租约文件
import re  # 校验会话 id 的格式
import secrets  # 生成随机的会话 id 后缀
import shutil
import socket  # 写入者身份里的主机名
import sys  # 按平台选文件锁实现
import tempfile  # 判断 /tmp 等临时工作区
import threading  # 保护索引与会话缓存并发访问
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, fields, replace  # 定义数据类
from datetime import UTC, datetime  # 创建时间戳
from pathlib import Path  # 文件路径
from typing import TYPE_CHECKING, Any, Literal, cast  # Any=任意类型；cast=类型检查器断言

from xsgent.agent.context_snapshots import redact_snapshot_text
from xsgent.agent.goal import (
    GoalState,
    GoalStatus,
    GoalVerifyMode,
    Verdict,
    new_goal,
    updated_goal,
    validate_token_budget,
)
from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
    effective_child_permission,
    is_wider_mode,
    with_network_access,
    with_strict_isolation,
)
from xsgent.agent.storage import (
    SESSION_ID_PATTERN,
    TAIL_SIG_BYTES,
    FileFingerprint,
    IncrementalRead,
    LocalSessionLog,
    SealResult,
    SessionLog,
    StorageError,
)
from xsgent.agent.todo import TodoItem, parse_todos, todos_to_dicts
from xsgent.config import (
    DEFAULT_AGENT_NAME,
    DEFAULT_USER_NAME,
    REASONING_EFFORTS,
    normalize_display_name,
    normalize_model_name,
    xsgent_home,
)
from xsgent.llm import TokenUsage, UsageSample  # Token 用量与单次采样数据结构
from xsgent.logs import get_logger  # 运行日志

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.privacy_proxy import PrivacyScope
    from xsgent.project_context import InstructionFingerprint

_log = get_logger(__name__)


class SessionError(Exception):
    """会话不存在、文件损坏或 id 不合法。"""


class SessionBusyError(SessionError):
    """会话正被另一个进程（另一个 TUI / Web / 命令行）占用：不在这里同时跑回合。"""


# ---- 多端写入：写入者身份、跨进程租约与外部改动检测 ------------------------------

_WRITER_KINDS = {"tui": "TUI", "web": "Web", "cli": "命令行"}
_writer_kind = "cli"


def set_writer_kind(kind: str) -> None:
    """声明本进程是哪一端（tui / web / cli）；写入会话的每一行都会带上它。"""
    global _writer_kind
    _writer_kind = kind


def writer_identity() -> str:
    """本进程的写入者标识，形如 ``web@devbox:707924``。"""
    return f"{_writer_kind}@{socket.gethostname()}:{os.getpid()}"


def describe_writer(identity: object) -> str:
    """把写入者标识转成给人看的文字，如“Web（pid 707924）”；别的机器带上主机名。"""
    if not isinstance(identity, str) or "@" not in identity:
        return "未知来源（旧版本或手工修改）"
    kind, _, rest = identity.partition("@")
    host, _, pid = rest.rpartition(":")
    name = _WRITER_KINDS.get(kind, kind)
    where = f"pid {pid}" if host == socket.gethostname() else f"{host} pid {pid}"
    return f"{name}（{where}）"


def _optional_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    return None


@dataclass(frozen=True)
class ExternalChange:
    """别的进程写入的改动摘要：谁写的、改了什么。"""

    writers: tuple[str, ...]  # 写入者标识（去重、按出现顺序）
    user_messages: int = 0
    assistant_messages: int = 0
    tool_messages: int = 0
    other: tuple[str, ...] = ()  # 其他改动的简短描述（改名、归档、换模型……）

    @classmethod
    def from_events(cls, events: list[dict[str, Any]]) -> ExternalChange:
        writers: list[str] = []
        counts = {"user": 0, "assistant": 0, "tool": 0}
        other: list[str] = []
        labels = {
            "session/title": "改了标题",
            "session/archive": "改了归档状态",
            "session/model": "换了模型",
            "compaction": "压缩了上下文",
            "goal": "改了目标",
            "goal/cleared": "清除了目标",
            "todos": "更新了任务清单",
            "sandbox/mode": "改了权限",
            "approval/policy": "改了权限",
            "permission/isolation": "改了隔离策略",
            "approval/rule": "改了审批记忆",
            "checkpoint": "打了检查点",
            "feedback": "评价了回答",
        }
        for event in events:
            by = str(event.get("by", ""))
            if by not in writers:
                writers.append(by)
            kind = event.get("type")
            if kind == "message":
                message = event.get("message")
                role = message.get("role") if isinstance(message, dict) else None
                if role in counts:
                    counts[str(role)] += 1
            elif isinstance(kind, str) and kind in labels and labels[kind] not in other:
                other.append(labels[kind])
        return cls(
            writers=tuple(writers),
            user_messages=counts["user"],
            assistant_messages=counts["assistant"],
            tool_messages=counts["tool"],
            other=tuple(other),
        )

    def describe(self) -> str:
        """一句话说明，如“Web（pid 707924）追加了 2 条消息（提问 1、回答 1），改了标题”。"""
        who = "、".join(describe_writer(item) for item in self.writers)
        parts: list[str] = []
        total = self.user_messages + self.assistant_messages + self.tool_messages
        if total:
            detail = "、".join(
                f"{label} {count}"
                for label, count in (
                    ("提问", self.user_messages),
                    ("回答", self.assistant_messages),
                    ("工具结果", self.tool_messages),
                )
                if count
            )
            parts.append(f"追加了 {total} 条消息（{detail}）")
        parts.extend(self.other)
        return f"{who}{'，'.join(parts) if parts else '写入了会话'}"


# 重新加载时不覆盖的字段：只在本进程内存里的运行时状态与持久化位置
_RUNTIME_ONLY_FIELDS = frozenset(
    {
        "stats",
        "_privacy_scope",
        "swarm",
        "branch_engine",
        "on_branch_usage",
        "subagents",
        "subagent_sessions",
        "sandbox_cap",
        "store",
        "path",
        "writer_token",
        "active_turn_id",
        "cancel_intent",
        "_event_ids",
        "_verification_reports",
    }
)


class SessionLease:
    """会话的跨进程独占租约：锁住 ``<会话id>.lock``，文件里写着持有者，供被拒的一方说明。"""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @classmethod
    def acquire(cls, path: Path, activity: str) -> SessionLease:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        if not _try_lock(fd):
            raw = ""
            try:
                raw = os.read(fd, 4096).decode("utf-8", errors="replace")
            except OSError:  # Windows 上被锁住的区域读不了：只是说不清持有者
                pass
            finally:
                os.close(fd)
            raise SessionBusyError(_busy_message(raw))
        owner = {
            "by": writer_identity(),
            "activity": activity,
            "since": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, json.dumps(owner, ensure_ascii=False).encode("utf-8"))
        return cls(path, fd)

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
        _unlock(fd)
        os.close(fd)

    def __enter__(self) -> SessionLease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _cache_observed_tokens(event: dict[str, Any]) -> int:
    prompt = _optional_nonneg_int(event.get("prompt_tokens")) or 0
    explicit = _optional_nonneg_int(event.get("cache_observed_prompt_tokens"))
    if explicit is not None:
        return min(prompt, explicit)
    if event.get("cache_reported") is True or (
        _optional_nonneg_int(event.get("cached_tokens")) or 0
    ):
        return prompt
    return 0


def _busy_message(raw: str) -> str:
    try:
        owner = json.loads(raw)
    except ValueError:
        owner = {}
    if not isinstance(owner, dict):
        owner = {}
    who = describe_writer(owner.get("by"))
    since = str(owner.get("since", ""))[11:16]  # HH:MM
    activity = owner.get("activity") or "回合"
    when = f"，{since} 开始" if since else ""
    return (
        f"这个会话正在{who}里运行{activity}{when}。"
        "等那边结束或在那边中断后再发；也可以新建一个会话并行工作。"
    )


def _try_lock(fd: int) -> bool:
    """非阻塞地给文件加独占锁；被别的进程占着返回 False。"""
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)  # msvcrt 从当前位置起锁
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


# 会话 id 只允许字母、数字、下划线和连字符，防止被当作路径拼进文件路径
# （SESSION_ID_PATTERN 由存储适配层统一定义）
# 自动生成的会话标题最长保留多少个字符
MAX_SESSION_TITLE_CHARS = 30


def _now_iso() -> str:
    """当前本地时间的 ISO 字符串，带时区偏移与毫秒精度。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def default_sessions_dir() -> Path:
    """默认会话目录：~/.xsgent/sessions。"""
    return xsgent_home() / "sessions"


@functools.lru_cache(maxsize=512)
def _resolve_path_cached(raw: str) -> Path:
    """缓存常见工作区路径的规范化解析，避免列会话时重复触发 lstat 系统调用。"""
    return Path(raw).expanduser().resolve()


def is_temp_workspace(cwd: str | Path) -> bool:
    """工作目录是否位于系统临时目录（如 /tmp）下。"""
    try:
        return _resolve_path_cached(str(cwd)).is_relative_to(
            _resolve_path_cached(tempfile.gettempdir())
        )
    except (OSError, RuntimeError):
        return False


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


TurnOutcome = Literal["completed", "cancelled", "failed", "interrupted"]
_TURN_OUTCOMES = frozenset({"completed", "cancelled", "failed", "interrupted"})


def _utc_now_iso() -> str:
    """UTC ISO-8601 秒级时间戳（以 Z 结尾），用于回合占位/收尾事件。"""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _turn_user_preview(text: str) -> str:
    """将用户输入压成单行并脱敏后截取前 200 字，作为恢复提示预览。"""
    flat = " ".join((text or "").split())
    return redact_snapshot_text(flat)[:200]


@dataclass(frozen=True)
class TurnClaim:
    """一次正式回合执行前的写前占位记录，用于崩溃后精确识别中断点。"""

    turn_id: str
    request_id: str
    user_preview: str
    started_at: str
    pid: int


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
    # 每次模型调用的用量、缓存与速率采样（从 JSONL usage 事件重放）
    usage_history: list[UsageSample] = field(default_factory=list)
    # 原始 assistant 消息下标 → usage_history 下标（供历史回放还原每步耗时与 token）
    step_usage_indices: dict[int, int] = field(default_factory=dict)
    # 原始消息下标 → 发送 ISO 时间戳（供回放展示每条消息时间）
    message_timestamps: dict[int, str] = field(default_factory=dict)
    # 工具调用 call_id → 执行耗时（ms，从 tool/executed 事件重放）
    tool_durations_ms: dict[str, int] = field(default_factory=dict)
    # 已完成回合累计 Harness 主动运行时间（ms，不含审批/等待询问）
    active_ms: int = 0
    has_turn_timing: bool = False
    _pending_main_usage_idx: int | None = field(default=None, repr=False, compare=False)
    permission: PermissionState = field(default_factory=PermissionState)  # 当前有效权限状态
    _strict_tmp: tempfile.TemporaryDirectory[str] | None = field(
        default=None, repr=False, compare=False
    )
    goal: GoalState | None = None  # 当前长任务目标（/goal），没有时为 None
    todos: list[TodoItem] = field(default_factory=list)  # 任务清单（todo_write）
    # 审批记忆：“本会话始终允许”的规则（工具 / 命令前缀 / 升权目标），见 approval_rule_for
    approval_rules: list[str] = field(default_factory=list)
    # git 检查点（H9）：每个用户回合开始前的工作区快照，dict(index, ref, commit, label, at)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    # 用户对助手回答的点赞/点踩评价：raw_index -> "up" | "down"
    feedback: dict[int, str] = field(default_factory=dict)
    environment_snapshot: tuple[str, str] | None = field(default=None, repr=False)
    instructions_snapshot: tuple[str, str] | None = field(default=None, repr=False)
    persona_snapshot: str | None = field(default=None, repr=False)
    notified_instructions_hash: str | None = field(default=None, repr=False)
    notified_instructions_text: str | None = field(default=None, repr=False)
    notified_persona_hash: str | None = field(default=None, repr=False)
    notified_persona_text: str | None = field(default=None, repr=False)
    # 每个回合会新建 Agent，文件指纹随本地会话复用，重新加载时失效。
    instructions_fp: InstructionFingerprint | None = field(default=None, repr=False, compare=False)
    persona_fp: tuple[tuple[str, int, int], ...] | None = field(
        default=None, repr=False, compare=False
    )
    permission_prompt_snapshot: str | None = field(default=None, repr=False)
    notified_permission: tuple[str, ...] | None = field(default=None, repr=False)
    # 效率统计（/stats，见 agent/stats.py）：只在内存，随进程结束
    stats: Any = field(default=None, repr=False, compare=False)
    # 0047: only in memory; never serialized into session logs.
    _privacy_scope: PrivacyScope | None = field(default=None, repr=False, compare=False)
    # 最近一次 /swarm 或分支引擎的运行时，供 /swarm board 与 /branch 查看；只在内存
    swarm: Any = field(default=None, repr=False, compare=False)
    branch_engine: Any = field(default=None, repr=False, compare=False)
    on_branch_usage: Callable[[TokenUsage], None] | None = field(
        default=None, repr=False, compare=False
    )
    user_name: str = DEFAULT_USER_NAME  # 用户的显示名称
    agent_name: str = DEFAULT_AGENT_NAME  # 助手的显示名称
    # 子会话元信息：根会话的 parent_id/root_id 为 None、depth=0
    parent_id: str | None = None  # 直接父会话 id
    root_id: str | None = None  # 所属委派树的根会话 id
    depth: int = 0  # 在委派树中的深度（根为 0）
    label: str | None = None  # 子代理展示/审计标签，例如 subagent-1
    # 本会话显式指定的模型；None 表示使用全局默认模型（配置里的 model）
    model: str | None = None
    branch_model: str | None = None  # 只覆盖本会话新分支的默认模型
    # 本会话指定的思考强度：None 表示跟随全局设置，"auto" 表示明确不指定，其余是档位
    reasoning_effort: str | None = None
    # 本会话是否生成下一问建议：None 表示跟随全局设置，True/False 表示本会话显式覆盖
    suggest_next: bool | None = None
    # 本会话派生的子代理累计用量（从 subagent/completed 事件重放）
    subagent_usage: TokenUsage = field(default_factory=TokenUsage)
    # 委派树共享的最新状态。只在内存更新阶段，不把高频进度写入日志。
    subagents: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    # 委派树共享的子会话对象（child_id -> Session），供 TUI 实时查看子代理内部调用；只在内存
    subagent_sessions: dict[str, Session] = field(default_factory=dict, repr=False, compare=False)
    # 子会话内存沙箱上限（如只读 verifier/explorer 设为 READ_ONLY）；不写盘
    sandbox_cap: SandboxMode | None = field(default=None, repr=False, compare=False)
    # 压缩状态：逻辑消息 = [检查点摘要] + 原始消息[boundary:]，原始日志不删除
    raw_message_count: int = field(default=0, repr=False, compare=False)
    compaction_boundary: int = field(default=0, repr=False, compare=False)
    compaction_summary: str | None = field(default=None, repr=False, compare=False)
    compaction_count: int = 0  # 压缩发生次数（仅展示/审计）
    # 负责落盘的仓库；None 表示只放内存（单元测试用）
    store: SessionStore | None = field(default=None, repr=False, compare=False)
    path: Path | None = field(default=None, repr=False, compare=False)  # 会话文件路径
    # 本进程已经读过的会话文件字节数：之后出现的、不是本进程写的行就是别处的改动
    synced_offset: int = field(default=0, repr=False, compare=False)
    # 本对象写入时带的随机令牌：同一进程里别的会话对象写的同一文件，也能认出是“别处”
    writer_token: str = field(
        default_factory=lambda: secrets.token_hex(4), repr=False, compare=False
    )
    # 当前正在执行的回合 ID（由 Agent.run 设置，用于把本回合的事件串成树）
    active_turn_id: str | None = field(default=None, repr=False, compare=False)
    # 最近一次尚未收尾的正式回合占位（turn/claim 事件重放结果）
    active_turn_claim: TurnClaim | None = field(default=None, repr=False)
    # 取消意图（仅内存）：调用方在 cancel 前登记，Agent 收尾时消费为 cancel_reason/source
    cancel_intent: tuple[str, str] | None = field(default=None, repr=False, compare=False)
    # 本进程已写入的 event_id（仅内存），用于 (session_id,event_id) 幂等去重
    _event_ids: set[str] = field(default_factory=set, repr=False, compare=False)
    # 本进程收到的验证报告摘要（仅内存，供完成宣称旁路记录核对最近报告）
    _verification_reports: list[dict[str, Any]] = field(
        default_factory=list, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        # 直接带 messages 构造的会话（测试/外部）把现有消息都当成原始消息
        if self.raw_message_count == 0 and self.messages and self.compaction_summary is None:
            self.raw_message_count = len(self.messages)

    def request_cancel(self, reason: str = "user_stop", source: str = "user") -> None:
        """登记取消意图（仅内存）；取消发起方在发出 cancel 前调用，Agent 收尾时消费。"""
        self.cancel_intent = (reason, source)

    def consume_cancel_intent(self) -> tuple[str, str] | None:
        """取出并清除取消意图，避免残留影响后续回合。"""
        intent = self.cancel_intent
        self.cancel_intent = None
        return intent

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

    def sync_external(self) -> ExternalChange | None:
        """检查别的进程（另一个 TUI / Web / 命令行）有没有写过这个会话；有就重新加载。

        返回这次发现的改动摘要（谁、改了什么）；没有改动返回 None。内存对象原地更新，
        界面与 agent 持有的引用继续有效。
        """
        if self.store is None or self.path is None:
            return None
        change = self.store.read_external_changes(self)
        if change is None:
            return None
        fresh = self.store.load(self.id)
        for item in fields(self):
            if item.name in _RUNTIME_ONLY_FIELDS or item.name == "_strict_tmp":
                continue
            setattr(self, item.name, getattr(fresh, item.name))
        return change

    def append_message(self, message: ChatCompletionMessageParam, *, at: str | None = None) -> None:
        """追加一条消息到内存，并立即写入会话文件（如果有 store）。"""
        self.messages.append(message)  # 内存里的历史
        self.raw_message_count += 1  # 检查点消息不经过这里，这里只记原始消息
        msg_at = at if isinstance(at, str) and at else _now_iso()
        self.message_timestamps[self.raw_message_count - 1] = msg_at
        if message.get("role") == "assistant" and self._pending_main_usage_idx is not None:
            self.step_usage_indices[self.raw_message_count - 1] = self._pending_main_usage_idx
            self._pending_main_usage_idx = None
        if self.store is not None:  # 没有 store 的会话（单元测试用）只留在内存
            event: dict[str, Any] = {"type": "message", "message": message, "at": msg_at}
            if self.active_turn_id:
                event["turn_id"] = self.active_turn_id
            self.store.append_event(self.id, event, token=self.writer_token)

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
        # 压缩本就会重算历史前缀，同步清空冻结快照以零额外缓存成本刷新基线
        self._reset_prompt_snapshots()

    def _reset_prompt_snapshots(self) -> None:
        self.environment_snapshot = None
        self.instructions_snapshot = None
        self.persona_snapshot = None
        self.notified_instructions_hash = None
        self.notified_instructions_text = None
        self.notified_persona_hash = None
        self.notified_persona_text = None
        self.instructions_fp = None
        self.persona_fp = None
        self.permission_prompt_snapshot = None
        self.notified_permission = None

    def record_instructions_notified(self, workspace: str, digest: str, note: str) -> None:
        """记录最近一次项目指令增量通报，重复摘要不重复落盘。"""
        if self.notified_instructions_hash == digest:
            return
        self.notified_instructions_hash = digest
        self.notified_instructions_text = note
        self.record_telemetry(
            "session/instructions_notified",
            {"workspace": workspace, "sha256": digest, "note": note},
        )

    def record_persona_notified(self, digest: str, note: str) -> None:
        """记录最近一次人设增量通报，重复摘要不重复落盘。"""
        if self.notified_persona_hash == digest:
            return
        self.notified_persona_hash = digest
        self.notified_persona_text = note
        self.record_telemetry(
            "session/persona_notified",
            {"sha256": digest, "note": note},
        )

    def record_permission_notified(self, state: PermissionState) -> None:
        """记录已向模型通报过的权限状态（避免跨轮重复追加权限变更通知）。"""
        key = state.notice_key()
        if self.notified_permission == key:
            return
        self.notified_permission = key
        self.record_telemetry(
            "session/permission_notified",
            {
                "sandbox": key[0],
                "approval": key[1],
                "strict": state.strict_isolation,
                "network": state.network_mode,
            },
        )

    def clear_prompt_snapshots(self, *, reason: str = "manual") -> None:
        """清空会话冻结的系统提示词快照，下一回合将重新采集并重建前缀缓存。"""
        self._reset_prompt_snapshots()
        self.record_telemetry("session/prompt_snapshots_cleared", {"reason": reason})

    def claim_turn(
        self,
        *,
        turn_id: str,
        request_id: str = "",
        user_preview: str = "",
    ) -> TurnClaim:
        """记录一次正式回合的写前占位（仅主会话落盘）；返回占位对象供收尾配对。"""
        claim = TurnClaim(
            turn_id=turn_id,
            request_id=request_id,
            user_preview=_turn_user_preview(user_preview),
            started_at=_utc_now_iso(),
            pid=os.getpid(),
        )
        if self.depth != 0:
            return claim
        self.active_turn_claim = claim
        self.append_audit_event(
            {
                "type": "turn/claim",
                "turn_id": claim.turn_id,
                "request_id": claim.request_id,
                "user_preview": claim.user_preview,
                "started_at": claim.started_at,
                "pid": claim.pid,
            }
        )
        return claim

    def finish_turn(self, turn_id: str, *, outcome: TurnOutcome) -> None:
        """闭合一次正式回合占位（严格按 turn_id 配对；不匹配或重复调用均忽略）。"""
        if outcome not in _TURN_OUTCOMES:
            raise ValueError(f"不支持的回合结束结果：{outcome!r}")
        if self.depth != 0:
            return
        claim = self.active_turn_claim
        if claim is None or claim.turn_id != turn_id:
            return
        self.active_turn_claim = None
        self.append_audit_event(
            {
                "type": "turn/finish",
                "turn_id": turn_id,
                "outcome": outcome,
                "finished_at": _utc_now_iso(),
            }
        )

    def record_usage(
        self,
        usage: TokenUsage,
        *,
        duration_ms: int | None = None,
        ttft_ms: int | None = None,
        generation_ms: int | None = None,
        model: str | None = None,
        purpose: str | None = None,
    ) -> None:
        """累加一次模型调用的用量，记录耗时/速率采样，并写入一条 usage 事件。"""
        self.usage = self.usage + usage  # 使用 TokenUsage.__add__ 得到新对象
        if self.on_branch_usage is not None:
            self.on_branch_usage(self.usage)
        now = _now_iso()
        sample = UsageSample(
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            cached_tokens=usage.cached_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            duration_ms=duration_ms,
            ttft_ms=ttft_ms,
            generation_ms=generation_ms,
            model=model or self.model,
            purpose=purpose or "main",
            at=now,
            cache_reported=usage.cache_reported or usage.cached_tokens > 0,
            cache_observed_prompt_tokens=usage.observed_cache_prompt_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            cache_write_5m_tokens=usage.cache_write_5m_tokens,
            cache_write_1h_tokens=usage.cache_write_1h_tokens,
            cache_write_observed_prompt_tokens=usage.observed_cache_write_prompt_tokens,
        )
        self.usage_history.append(sample)
        if purpose in (None, "", "main"):
            self._pending_main_usage_idx = len(self.usage_history) - 1
        if self.store is not None:
            event: dict[str, Any] = {
                "type": "usage",
                "at": now,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
                "cached_tokens": usage.cached_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
                "cache_reported": usage.cache_reported or usage.cached_tokens > 0,
                "cache_observed_prompt_tokens": usage.observed_cache_prompt_tokens,
            }
            if usage.cache_write_tokens is not None:
                event["cache_write_tokens"] = usage.cache_write_tokens
                event["cache_write_observed_prompt_tokens"] = (
                    usage.observed_cache_write_prompt_tokens
                )
            if usage.cache_write_5m_tokens is not None:
                event["cache_write_5m_tokens"] = usage.cache_write_5m_tokens
            if usage.cache_write_1h_tokens is not None:
                event["cache_write_1h_tokens"] = usage.cache_write_1h_tokens
            if self.active_turn_id:
                event["turn_id"] = self.active_turn_id
            if duration_ms is not None:
                event["duration_ms"] = duration_ms
            if ttft_ms is not None:
                event["ttft_ms"] = ttft_ms
            if generation_ms is not None:
                event["generation_ms"] = generation_ms
            if sample.model:
                event["model"] = sample.model
            if purpose:
                event["purpose"] = purpose
            self.store.append_event(self.id, token=self.writer_token, event=event)

    def private_tmp_dir(self, *, create: bool = True) -> Path | None:
        """返回本会话私有临时目录 `<sessions_dir>/<id>/tmp`（权限 0700，设计 0025）。"""
        if self.permission.strict_isolation:
            # 不把控制面会话目录挂入严格沙箱。临时目录生命周期归属当前会话对象。
            if self._strict_tmp is None and create:
                self._strict_tmp = tempfile.TemporaryDirectory(prefix="xsgent-role-")
            return Path(self._strict_tmp.name) if self._strict_tmp is not None else None
        if self.path is None:
            return None
        tmp_dir = self.path.with_suffix("") / "tmp"
        if create:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(tmp_dir, 0o700)
        return tmp_dir

    def append_audit_event(self, event: dict[str, Any]) -> None:
        """追加一条只用于审计的事件（带时间戳），不进入模型 transcript。"""
        payload = dict(event)
        payload.setdefault("at", _now_iso())
        if self.active_turn_id and "turn_id" not in payload:
            payload["turn_id"] = self.active_turn_id
        event_id = payload.get("event_id")
        if isinstance(event_id, str) and event_id:
            if event_id in self._event_ids:
                return
            self._event_ids.add(event_id)
        if self.store is not None:
            self.store.append_event(self.id, payload, token=self.writer_token)

    def record_telemetry(self, event_type: str, payload: dict[str, Any]) -> None:
        """安全写入一条结构化遥测事件（带 schema_v / at / turn_id），失败不影响主流程。"""
        if event_type == "tool/executed":
            call_id = payload.get("call_id")
            dur = _optional_nonneg_int(payload.get("duration_ms"))
            if isinstance(call_id, str) and call_id and dur is not None:
                self.tool_durations_ms[call_id] = dur
        elif event_type == "turn/completed" and isinstance(payload, dict):
            timing = payload.get("timing_ms")
            if isinstance(timing, dict):
                active = _optional_nonneg_int(timing.get("active"))
                if active is not None:
                    self.active_ms += active
                    self.has_turn_timing = True
        elif event_type.startswith("branch/") or event_type == "worktree/applied":
            turn_id = payload.get("turn_id") or self.active_turn_id
            branch_payload = {**payload, "turn_id": turn_id} if turn_id else payload
            usage_delta = _apply_branch_event_to_projection(
                self.subagents, event_type, branch_payload
            )
            if usage_delta is not None:
                self.subagent_usage = self.subagent_usage + usage_delta
        elif event_type == "harness/verification_report":
            rec = dict(payload)
            rec.setdefault("at", _now_iso())
            if self.active_turn_id and "turn_id" not in rec:
                rec["turn_id"] = self.active_turn_id
            self._verification_reports.append(rec)
            if len(self._verification_reports) > 50:
                del self._verification_reports[:-50]
        if self.store is None:
            return
        event: dict[str, Any] = {
            "type": event_type,
            "schema_v": 1,
            **payload,
        }
        event.setdefault("event_id", f"ev-{secrets.token_hex(8)}")
        try:
            self.append_audit_event(event)
        except SessionError as exc:
            _log.debug("写入遥测事件 %s 失败：%s", event_type, exc)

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

    @property
    def harness_active_ms(self) -> int:
        """本会话 Harness 累计主动运行时间（ms，排除审批/等待询问）；旧会话按模型与工具耗时兜底。"""
        if self.has_turn_timing:
            return self.active_ms
        model_ms = sum(
            s.duration_ms or 0 for s in self.usage_history if s.purpose in ("main", None, "")
        )
        return model_ms + sum(self.tool_durations_ms.values())

    def step_usage_for(self, raw_index: int) -> UsageSample | None:
        """按原始消息下标返回该步 assistant 调用的主用量采样（没有则返回 None）。"""
        idx = self.step_usage_indices.get(raw_index)
        if idx is None or not (0 <= idx < len(self.usage_history)):
            return None
        return self.usage_history[idx]

    def message_timestamp_for(self, raw_index: int) -> str | None:
        """按原始消息下标返回该条消息的 ISO 时间戳（没有则返回 None）。"""
        return self.message_timestamps.get(raw_index)

    def raw_index_for(self, logical_index: int) -> int | None:
        """把当前 messages 里的逻辑下标换算成原始消息下标（跨压缩稳定）。"""
        if logical_index < 0 or logical_index >= len(self.messages):
            return None
        if self.compaction_summary is None:
            return logical_index
        if logical_index == 0:
            return None
        return self.compaction_boundary + logical_index - 1

    def set_feedback(
        self,
        raw_index: int,
        rating: str,
        *,
        model: str | None = None,
        turn_id: str | None = None,
    ) -> str:
        """记录或取消对某条回答的点赞（up）/ 点踩（down）评价，并写入会话日志。"""
        if rating not in ("up", "down", ""):
            raise ValueError(f"评价类型不合法：{rating!r}")
        if raw_index < 0:
            raise ValueError(f"消息下标不合法：{raw_index}")
        if rating:
            self.feedback[raw_index] = rating
        else:
            self.feedback.pop(raw_index, None)
        event: dict[str, Any] = {
            "type": "feedback",
            "raw_index": raw_index,
            "rating": rating,
        }
        if model:
            event["model"] = model
        if turn_id:
            event["turn_id"] = turn_id
        self.append_audit_event(event)
        return rating

    @property
    def is_blank(self) -> bool:
        """没发过消息、也没有标题/目标/待办/检查点的会话：离开时可以直接删掉。"""
        return not (
            self.messages
            or self.raw_message_count
            or self.title
            or self.goal is not None
            or self.todos
            or self.checkpoints
            or self.archived
        )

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

    def set_branch_model(self, model: str | None) -> bool:
        """设置分支默认模型；None 恢复全局配置，不影响主模型。"""
        value = None if model is None else normalize_model_name(model, "分支模型名")
        if value == self.branch_model:
            return False
        self.append_audit_event({"type": "session/branch_model", "model": value})
        self.branch_model = value
        return True

    def set_reasoning_effort(self, effort: str | None) -> bool:
        """设置或清除本会话的思考强度并追加 session/effort 事件；无变化返回 False。

        None 表示清除、跟随全局设置；"auto" 表示本会话明确不指定；其余必须是已知档位。
        """
        if effort is not None and effort != "auto" and effort not in REASONING_EFFORTS:
            raise ValueError(f"思考强度只能是 auto 或 {' / '.join(REASONING_EFFORTS)}")
        if effort == self.reasoning_effort:
            return False
        self.append_audit_event({"type": "session/effort", "effort": effort})
        self.reasoning_effort = effort
        return True

    def set_suggest_next(self, enabled: bool | None) -> bool:
        """设置或清除本会话的下一问建议开关并追加 session/suggest 事件；无变化返回 False。

        None 表示跟随全局设置；True/False 表示本会话显式开启/关闭。
        """
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("suggest_next 必须是布尔值或 None")
        if enabled == self.suggest_next:
            return False
        self.append_audit_event({"type": "session/suggest", "enabled": enabled})
        self.suggest_next = enabled
        return True

    @property
    def branches(self) -> dict[str, dict[str, Any]]:
        """统一分支运行态内存投影（与 subagents 同源别名，兼容旧 TUI/Web 面板）。"""
        return self.subagents

    def record_subagent_started(
        self,
        *,
        child_id: str,
        label: str,
        description: str,
        model: str | None = None,
        extra: dict[str, Any] | None = None,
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
        if extra:
            event.update(extra)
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
        extra: dict[str, Any] | None = None,
    ) -> None:
        """记录一次子代理结束：状态、子会话完整 5 维用量与摘要，并累计到子代理用量。"""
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
                "cached_tokens": usage.cached_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
                "cache_observed_prompt_tokens": usage.observed_cache_prompt_tokens,
            },
        }
        if model:
            event["model"] = model
        if summary:
            event["summary"] = summary
        if error:
            event["error"] = error
        if extra:
            event.update(extra)
        self.append_audit_event(event)
        self.subagents[child_id] = event
        self.subagent_usage = self.subagent_usage + usage

    def set_permission_state(self, new_state: PermissionState) -> bool:
        """把两条轴更新到 new_state，追加事件；状态没变化时返回 False。

        追加顺序：先写实际变化的轴事件，再写 preset 审计事件。重放只认轴事件，
        所以即使两条写入之间崩溃，文件里的有效状态也已经是完整的新轴。
        """
        current = self.permission
        if new_state.strict_isolation and new_state.sandbox is SandboxMode.DANGER_FULL_ACCESS:
            raise ValueError("严格隔离不能与 danger-full-access 共存；请先显式关闭严格隔离")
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
        if (new_state.strict_isolation, new_state.network_mode) != (
            current.strict_isolation,
            current.network_mode,
        ):
            events.append(
                {
                    "type": "permission/isolation",
                    "strict": new_state.strict_isolation,
                    "network": new_state.network_mode,
                    "at": timestamp,
                }
            )
        new_preset = new_state.preset_name
        if new_preset != "custom" and new_preset != current.preset_name:
            events.append({"type": "permission/preset", "preset": new_preset, "at": timestamp})

        if self.store is not None:
            for event in events:
                self.store.append_event(self.id, event, token=self.writer_token)
        self.permission = new_state
        return True

    def propagate_permission_to_children(self) -> tuple[list[Session], list[Session]]:
        """沿 ``parent_id`` 链按拓扑顺序把本会话权限同步给内存中已有的后代子会话。

        只处理 ``self`` 的后代，绝不触碰祖先或兄弟节点；使用 ``visited`` 集合防止循环
        ``parent_id`` 导致死循环。返回 ``(updated_children, clamped_children)``：
        前者为权限实际发生变化的子会话列表，后者为因 ``sandbox_cap`` 被钳制而未放宽
        到父级沙箱的子会话列表。
        """
        children_by_parent: dict[str, list[Session]] = {}
        for candidate in list(self.subagent_sessions.values()):
            if candidate.parent_id is not None:
                children_by_parent.setdefault(candidate.parent_id, []).append(candidate)

        updated: list[Session] = []
        clamped: list[Session] = []
        visited: set[str] = {self.id}
        queue: deque[tuple[Session, PermissionState]] = deque([(self, self.permission)])
        while queue:
            parent_node, parent_effective = queue.popleft()
            for child in children_by_parent.get(parent_node.id, ()):
                if child.id in visited:
                    continue
                visited.add(child.id)
                target = effective_child_permission(parent_effective, sandbox_cap=child.sandbox_cap)
                if child.sandbox_cap is not None and is_wider_mode(
                    parent_effective.sandbox, child.sandbox_cap
                ):
                    clamped.append(child)
                if child.permission != target:
                    child.set_permission_state(target)
                    updated.append(child)
                queue.append((child, target))
        return updated, clamped

    def set_permission(self, preset_name: str, *, propagate: bool = True) -> bool:
        """按预设名切换权限；未知预设名抛 ValueError。

        默认（``propagate=True``）在状态实际变化时同步传播给内存中已有的后代子会话。
        """
        if preset_name in ("strict-on", "strict-off"):
            target = with_strict_isolation(self.permission, enabled=preset_name == "strict-on")
        elif preset_name in ("network-allow", "network-deny"):
            if not self.permission.strict_isolation:
                raise ValueError("请先执行 /permission strict-on；兼容模式不提供网络隔离保证")
            target = with_network_access(self.permission, allow=preset_name == "network-allow")
        else:
            preset = PermissionState.from_preset(preset_name)
            target = replace(self.permission, sandbox=preset.sandbox, approval=preset.approval)
        changed = self.set_permission_state(target)
        if changed and propagate:
            self.propagate_permission_to_children()
        return changed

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
        verify_mode: GoalVerifyMode | None = None,
    ) -> GoalState:
        """新建或替换目标：重置轮数与用量基线，状态为 active。"""
        goal = new_goal(
            objective,
            token_budget=token_budget,
            usage_baseline=self.usage.total_tokens,
            check_command=check_command,
            verify_mode=verify_mode,
        )
        self._write_goal(goal)
        return goal

    def set_goal_status(
        self,
        status: GoalStatus,
        *,
        reason: str | None = None,
        pause_reason: str | None = None,
    ) -> GoalState:
        """修改目标状态并写快照；没有目标时抛 ValueError。"""
        goal = self._require_goal()
        changes: dict[str, Any] = {"status": status}
        if reason is not None:
            changes["last_reason"] = reason
        if pause_reason is not None:
            changes["pause_reason"] = pause_reason
        elif status is GoalStatus.ACTIVE:
            changes["pause_reason"] = None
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
                self.store.append_event(self.id, event, token=self.writer_token)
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
    last_run_at: float | None = None  # 最近一次实际运行（消息/回合/工具/分支）的时间戳

    @property
    def workspace_key(self) -> str:
        """区分工作区的键：本机为规范路径，远端带上机器（路径同名也不混在一起）。"""
        if self.remote is not None:
            return f"{self.remote}{self.cwd}"
        return str(_resolve_path_cached(self.cwd))


_INDEX_SCHEMA_VERSION = 3
_INDEX_SUMMARY_KEY = "session_index"
_INDEX_SUMMARY_VERSION = 1
_SESSION_CACHE_MAX = 64
_TAIL_SIG_BYTES = TAIL_SIG_BYTES
# 摘要扫描时可跳过完整 json.loads 的已知高频遥测事件类型前缀
_FAST_SKIP_PREFIXES = (
    b'{"type": "tool/executed"',
    b'{"type":"tool/executed"',
    b'{"type": "llm/call"',
    b'{"type":"llm/call"',
    b'{"type": "context/snapshot"',
    b'{"type":"context/snapshot"',
    b'{"type": "bg_job/',
    b'{"type":"bg_job/',
)
_TOOL_EXECUTED_PREFIXES = (
    b'{"type": "tool/executed"',
    b'{"type":"tool/executed"',
)
_RUN_EVENT_TYPES = frozenset(
    {
        "message",
        "turn/started",
        "turn/claim",
        "turn/finish",
        "turn/completed",
        "tool/executed",
        "subagent/started",
        "subagent/completed",
    }
)
_TAIL_AT_RE = re.compile(
    rb'"at"\s*:\s*"(\d{4}-\d{2}-\d{2}T[^"\\]{8,40})"'
    rb'(?:\s*,\s*"(?:turn_id|by|w)"\s*:\s*(?:"(?:[^"\\]|\\.)*"|null))*\s*\}\s*$'
)
_HEAD_AT_RE = re.compile(
    rb'^\{\s*"type"\s*:\s*"[^"\\]+"\s*,\s*"at"\s*:\s*"(\d{4}-\d{2}-\d{2}T[^"\\]{8,40})"'
)


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _extract_fast_at_timestamp(line: bytes) -> float | None:
    tail = line[-384:] if len(line) > 384 else line
    match = _TAIL_AT_RE.search(tail)
    if match is None and b'"at"' in line[:192]:
        match = _HEAD_AT_RE.search(line[:192])
    if match is None:
        return None
    try:
        return datetime.fromisoformat(match.group(1).decode("ascii")).timestamp()
    except (UnicodeDecodeError, ValueError):
        return None


def _is_run_event_kind(kind: Any, event: dict[str, Any] | None = None) -> bool:
    if not isinstance(kind, str):
        return False
    if kind in _RUN_EVENT_TYPES or kind.startswith("branch/"):
        return True
    if kind == "usage":
        purpose = event.get("purpose") if isinstance(event, dict) else None
        return purpose not in ("title", "suggest")
    return False


@dataclass(slots=True)
class _IndexEntry:
    """单个会话 JSONL 文件的摘要缓存条目（按 mtime_ns + size + ino 校验新鲜度）。"""

    mtime_ns: int
    size: int
    ino: int
    valid: bool
    manifest_mtime_ns: int = 0
    manifest_size: int = 0
    manifest_ino: int = 0
    is_child: bool = False
    created_at: str = ""
    cwd: str = ""
    remote: str | None = None
    title: str | None = None
    archived: bool = False
    raw_message_count: int = 0
    compaction_boundary: int = 0
    has_compaction: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    cache_observed_prompt_tokens: int = 0
    has_run: bool = False
    last_run_at: float | None = None

    @property
    def message_count(self) -> int:
        if self.has_compaction:
            return 1 + max(0, self.raw_message_count - self.compaction_boundary)
        return self.raw_message_count

    def matches_fingerprint(self, fp: FileFingerprint) -> bool:
        """活跃文件与封存清单的指纹是否都与索引条目一致。"""
        return (
            self.mtime_ns == fp.mtime_ns
            and self.size == fp.size
            and self.ino == fp.ino
            and self.manifest_mtime_ns == fp.manifest_mtime_ns
            and self.manifest_size == fp.manifest_size
            and self.manifest_ino == fp.manifest_ino
        )

    def to_summary(self, session_id: str, modified_at: float, *, tz: Any = None) -> SessionSummary:
        dt = (
            datetime.fromtimestamp(modified_at, tz=tz)
            if tz is not None
            else datetime.fromtimestamp(modified_at).astimezone()
        )
        updated_at = dt.isoformat(timespec="seconds")
        effective_last_run = self.last_run_at
        if effective_last_run is None and self.has_run:
            effective_last_run = modified_at
        return SessionSummary(
            id=session_id,
            title=self.title,
            created_at=self.created_at,
            updated_at=updated_at,
            cwd=self.cwd,
            message_count=self.message_count,
            usage=TokenUsage(
                prompt_tokens=self.prompt_tokens,
                completion_tokens=self.completion_tokens,
                total_tokens=self.total_tokens,
                cached_tokens=self.cached_tokens,
                reasoning_tokens=self.reasoning_tokens,
                cache_observed_prompt_tokens=self.cache_observed_prompt_tokens,
            ),
            modified_at=modified_at,
            archived=self.archived,
            remote=self.remote,
            last_run_at=effective_last_run,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "m": self.mtime_ns,
            "s": self.size,
            "i": self.ino,
            "mm": self.manifest_mtime_ns,
            "msz": self.manifest_size,
            "mio": self.manifest_ino,
            "v": self.valid,
            "ch": self.is_child,
            "ca": self.created_at,
            "cwd": self.cwd,
            "rm": self.remote,
            "t": self.title,
            "ar": self.archived,
            "mc": self.raw_message_count,
            "cb": self.compaction_boundary,
            "hc": self.has_compaction,
            "u": [
                self.prompt_tokens,
                self.completion_tokens,
                self.total_tokens,
                self.cached_tokens,
                self.reasoning_tokens,
            ],
            "cp": self.cache_observed_prompt_tokens,
            "hr": self.has_run,
            "lr": self.last_run_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> _IndexEntry | None:
        if not isinstance(data, dict):
            return None
        try:
            u = data.get("u") or (0, 0, 0, 0, 0)
            if not isinstance(u, list) or len(u) != 5:
                return None
            raw_lr = data.get("lr")
            last_run_at = (
                float(raw_lr)
                if isinstance(raw_lr, int | float) and not isinstance(raw_lr, bool)
                else None
            )
            return cls(
                mtime_ns=int(data["m"]),
                size=int(data["s"]),
                ino=int(data["i"]),
                valid=bool(data["v"]),
                manifest_mtime_ns=int(data.get("mm", 0)),
                manifest_size=int(data.get("msz", 0)),
                manifest_ino=int(data.get("mio", 0)),
                is_child=bool(data.get("ch", False)),
                created_at=str(data.get("ca", "")),
                cwd=str(data.get("cwd", "")),
                remote=data.get("rm") if isinstance(data.get("rm"), str) else None,
                title=data.get("t") if isinstance(data.get("t"), str) else None,
                archived=bool(data.get("ar", False)),
                raw_message_count=int(data.get("mc", 0)),
                compaction_boundary=int(data.get("cb", 0)),
                has_compaction=bool(data.get("hc", False)),
                prompt_tokens=int(u[0]),
                completion_tokens=int(u[1]),
                total_tokens=int(u[2]),
                cached_tokens=int(u[3]),
                cache_observed_prompt_tokens=int(data.get("cp", 0)),
                reasoning_tokens=int(u[4]),
                has_run=bool(data.get("hr", False)),
                last_run_at=last_run_at,
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _touch_run(self, event: dict[str, Any], event_mtime: float | None) -> None:
        self.has_run = True
        ts = _parse_iso_timestamp(event.get("at"))
        if ts is not None:
            if self.last_run_at is None or ts > self.last_run_at:
                self.last_run_at = ts
        elif event_mtime is not None and (
            self.last_run_at is None or event_mtime > self.last_run_at
        ):
            self.last_run_at = event_mtime

    def apply_event(self, event: dict[str, Any], *, event_mtime: float | None = None) -> bool:
        """在确认仅本进程追加且无外部插写时，原地增量更新索引条目；无法增量处理时返回 False。"""
        if not self.valid:
            return False
        kind = event.get("type")
        if kind == "meta":
            return False
        if self.is_child:
            return True
        if kind == "message":
            msg = event.get("message")
            if not isinstance(msg, dict) or "role" not in msg:
                return False
            self.raw_message_count += 1
            self._touch_run(event, event_mtime)
            return True
        if kind == "usage":
            try:
                self.prompt_tokens += int(event.get("prompt_tokens", 0))
                self.completion_tokens += int(event.get("completion_tokens", 0))
                self.total_tokens += int(event.get("total_tokens", 0))
                self.cached_tokens += int(event.get("cached_tokens", 0))
                self.reasoning_tokens += int(event.get("reasoning_tokens", 0))
                self.cache_observed_prompt_tokens += _cache_observed_tokens(event)
            except (TypeError, ValueError):
                return False
            if _is_run_event_kind(kind, event):
                self._touch_run(event, event_mtime)
            return True
        if kind == "session/title":
            raw_title = event.get("title")
            if not isinstance(raw_title, str):
                return False
            try:
                self.title = normalize_session_title(raw_title)
            except ValueError:
                return False
            return True
        if kind == "session/archive":
            self.archived = bool(event.get("archived", True))
            return True
        if kind == "compaction":
            raw_summary = event.get("summary")
            raw_boundary = event.get("boundary")
            trigger = event.get("trigger")
            if (
                not isinstance(raw_summary, str)
                or not raw_summary.strip()
                or isinstance(raw_boundary, bool)
                or not isinstance(raw_boundary, int)
                or raw_boundary < self.compaction_boundary
                or raw_boundary > self.raw_message_count
                or trigger not in ("manual", "auto")
            ):
                return False
            self.compaction_boundary = raw_boundary
            self.has_compaction = True
            return True
        # 其余非摘要相关事件（权限、目标、清单、模型、子代理完成等）：
        # 不影响摘要字段，仅按运行事件更新时间戳，避免每次追加都让索引失效
        if _is_run_event_kind(kind, event):
            self._touch_run(event, event_mtime)
        return True


@dataclass(slots=True)
class _ReplayState:
    """从 JSONL 重放出的可变中间状态，支持克隆为 Session 或按尾部增量续播。"""

    meta: dict[str, Any] | None = None
    raw_messages: list[ChatCompletionMessageParam] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    usage_history: list[UsageSample] = field(default_factory=list)
    step_usage_indices: dict[int, int] = field(default_factory=dict)
    message_timestamps: dict[int, str] = field(default_factory=dict)
    tool_durations_ms: dict[str, int] = field(default_factory=dict)
    active_ms: int = 0
    has_turn_timing: bool = False
    pending_main_usage_idx: int | None = None
    permission: PermissionState = field(default_factory=PermissionState)
    user_name: str = DEFAULT_USER_NAME
    agent_name: str = DEFAULT_AGENT_NAME
    title: str | None = None
    archived: bool = False
    compaction_boundary: int = 0
    compaction_summary: str | None = None
    compaction_count: int = 0
    goal: GoalState | None = None
    todos: list[TodoItem] = field(default_factory=list)
    approval_rules: list[str] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    feedback: dict[int, str] = field(default_factory=dict)
    model: str | None = None
    branch_model: str | None = None
    reasoning_effort: str | None = None
    suggest_next: bool | None = None
    sub_prompt: int = 0
    sub_completion: int = 0
    sub_total: int = 0
    sub_cached: int = 0
    sub_cache_observed: int = 0
    sub_reasoning: int = 0
    subagents: dict[str, dict[str, Any]] = field(default_factory=dict)
    environment_snapshot: tuple[str, str] | None = None
    instructions_snapshot: tuple[str, str] | None = None
    persona_snapshot: str | None = None
    notified_instructions_hash: str | None = None
    notified_instructions_text: str | None = None
    notified_persona_hash: str | None = None
    notified_persona_text: str | None = None
    permission_prompt_snapshot: str | None = None
    notified_permission: tuple[str, ...] | None = None
    has_run: bool = False
    last_run_at: float | None = None
    line_count: int = 0
    active_turn_claim: TurnClaim | None = None

    def _reset_prompt_snapshots(self) -> None:
        self.environment_snapshot = None
        self.instructions_snapshot = None
        self.persona_snapshot = None
        self.notified_instructions_hash = None
        self.notified_instructions_text = None
        self.notified_persona_hash = None
        self.notified_persona_text = None
        self.permission_prompt_snapshot = None
        self.notified_permission = None

    def clone(self) -> _ReplayState:
        return _ReplayState(
            meta=self.meta,
            raw_messages=list(self.raw_messages),
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.total_tokens,
            cached_tokens=self.cached_tokens,
            reasoning_tokens=self.reasoning_tokens,
            usage_history=list(self.usage_history),
            step_usage_indices=dict(self.step_usage_indices),
            message_timestamps=dict(self.message_timestamps),
            tool_durations_ms=dict(self.tool_durations_ms),
            active_ms=self.active_ms,
            has_turn_timing=self.has_turn_timing,
            pending_main_usage_idx=self.pending_main_usage_idx,
            permission=self.permission,
            user_name=self.user_name,
            agent_name=self.agent_name,
            title=self.title,
            archived=self.archived,
            compaction_boundary=self.compaction_boundary,
            compaction_summary=self.compaction_summary,
            compaction_count=self.compaction_count,
            goal=self.goal,
            todos=list(self.todos),
            approval_rules=list(self.approval_rules),
            checkpoints=list(self.checkpoints),
            feedback=dict(self.feedback),
            model=self.model,
            branch_model=self.branch_model,
            reasoning_effort=self.reasoning_effort,
            suggest_next=self.suggest_next,
            sub_prompt=self.sub_prompt,
            sub_completion=self.sub_completion,
            sub_total=self.sub_total,
            sub_cached=self.sub_cached,
            sub_cache_observed=self.sub_cache_observed,
            sub_reasoning=self.sub_reasoning,
            subagents=dict(self.subagents),
            environment_snapshot=self.environment_snapshot,
            instructions_snapshot=self.instructions_snapshot,
            persona_snapshot=self.persona_snapshot,
            notified_instructions_hash=self.notified_instructions_hash,
            notified_instructions_text=self.notified_instructions_text,
            notified_persona_hash=self.notified_persona_hash,
            notified_persona_text=self.notified_persona_text,
            permission_prompt_snapshot=self.permission_prompt_snapshot,
            notified_permission=self.notified_permission,
            has_run=self.has_run,
            last_run_at=self.last_run_at,
            line_count=self.line_count,
            active_turn_claim=self.active_turn_claim,
        )

    def apply_bytes(self, data: bytes, path: Path) -> None:
        """按行解析并重放原始字节块中的全部 JSONL 事件。"""
        line_no = self.line_count
        loads = json.loads
        raw_messages = self.raw_messages
        usage_history = self.usage_history
        checkpoints = self.checkpoints
        approval_rules = self.approval_rules
        feedback = self.feedback
        subagents = self.subagents

        for raw_line in data.splitlines():
            line_no += 1
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行不是合法 JSON") from exc
            if not isinstance(event, dict) or "type" not in event:
                raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行缺少 type")
            kind = event.get("type")
            if _is_run_event_kind(kind, event):
                self.has_run = True
                run_ts = _parse_iso_timestamp(event.get("at"))
                if run_ts is not None and (self.last_run_at is None or run_ts > self.last_run_at):
                    self.last_run_at = run_ts
            if kind == "message":
                message = event.get("message")
                if not isinstance(message, dict) or "role" not in message:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行消息格式不对")
                raw_messages.append(cast("ChatCompletionMessageParam", message))
                msg_at = event.get("at")
                if isinstance(msg_at, str) and msg_at:
                    self.message_timestamps[len(raw_messages) - 1] = msg_at
                if message.get("role") == "assistant" and self.pending_main_usage_idx is not None:
                    self.step_usage_indices[len(raw_messages) - 1] = self.pending_main_usage_idx
                    self.pending_main_usage_idx = None
            elif kind == "usage":
                try:
                    p_tok = int(event.get("prompt_tokens", 0))
                    c_tok = int(event.get("completion_tokens", 0))
                    t_tok = int(event.get("total_tokens", 0))
                    ca_tok = int(event.get("cached_tokens", 0))
                    r_tok = int(event.get("reasoning_tokens", 0))
                except (TypeError, ValueError) as exc:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行用量格式不对") from exc
                self.prompt_tokens += p_tok
                self.completion_tokens += c_tok
                self.total_tokens += t_tok
                self.cached_tokens += ca_tok
                self.reasoning_tokens += r_tok
                raw_model = event.get("model")
                raw_purpose = event.get("purpose")
                raw_at = event.get("at")
                usage_history.append(
                    UsageSample(
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        cached_tokens=ca_tok,
                        reasoning_tokens=r_tok,
                        duration_ms=_optional_nonneg_int(event.get("duration_ms")),
                        ttft_ms=_optional_nonneg_int(event.get("ttft_ms")),
                        generation_ms=_optional_nonneg_int(event.get("generation_ms")),
                        model=raw_model if isinstance(raw_model, str) else None,
                        purpose=raw_purpose if isinstance(raw_purpose, str) else "main",
                        at=raw_at if isinstance(raw_at, str) else None,
                        cache_reported=bool(event.get("cache_reported", False)) or ca_tok > 0,
                        cache_observed_prompt_tokens=_cache_observed_tokens(event),
                        cache_write_tokens=_optional_nonneg_int(event.get("cache_write_tokens")),
                        cache_write_5m_tokens=_optional_nonneg_int(
                            event.get("cache_write_5m_tokens")
                        ),
                        cache_write_1h_tokens=_optional_nonneg_int(
                            event.get("cache_write_1h_tokens")
                        ),
                        cache_write_observed_prompt_tokens=_optional_nonneg_int(
                            event.get("cache_write_observed_prompt_tokens")
                        ),
                    )
                )
                if raw_purpose in (None, "", "main"):
                    self.pending_main_usage_idx = len(usage_history) - 1
            elif kind == "meta":
                self.meta = event
            elif kind == "session/environment":
                root, note = event.get("workspace"), event.get("note")
                if isinstance(root, str) and isinstance(note, str):
                    self.environment_snapshot = (root, note)
            elif kind in ("session/instructions", "session/instructions_notified"):
                root, note = event.get("workspace"), event.get("note")
                if isinstance(root, str) and isinstance(note, str):
                    if kind == "session/instructions":
                        self.instructions_snapshot = (root, note)
                    elif (
                        self.instructions_snapshot is None or self.instructions_snapshot[0] != root
                    ):
                        continue
                    self.notified_instructions_text = note
                    digest = event.get("sha256")
                    self.notified_instructions_hash = (
                        digest
                        if isinstance(digest, str)
                        else hashlib.sha256(note.encode()).hexdigest()
                    )
            elif kind in ("session/persona", "session/persona_notified"):
                note = event.get("note")
                if isinstance(note, str):
                    if kind == "session/persona":
                        self.persona_snapshot = note
                    self.notified_persona_text = note
                    digest = event.get("sha256")
                    self.notified_persona_hash = (
                        digest
                        if isinstance(digest, str)
                        else hashlib.sha256(note.encode()).hexdigest()
                    )
            elif kind == "session/permission_snapshot":
                note = event.get("note")
                if isinstance(note, str):
                    self.permission_prompt_snapshot = note
                sandbox, approval = event.get("sandbox"), event.get("approval")
                if isinstance(sandbox, str) and isinstance(approval, str):
                    self.notified_permission = (
                        (sandbox, approval, "strict", str(event.get("network", "deny")))
                        if event.get("strict") is True
                        else (sandbox, approval)
                    )
            elif kind == "session/permission_notified":
                sandbox, approval = event.get("sandbox"), event.get("approval")
                if isinstance(sandbox, str) and isinstance(approval, str):
                    self.notified_permission = (
                        (sandbox, approval, "strict", str(event.get("network", "deny")))
                        if event.get("strict") is True
                        else (sandbox, approval)
                    )
            elif kind == "session/prompt_snapshots_cleared":
                self._reset_prompt_snapshots()
            elif kind == "compaction":
                raw_summary = event.get("summary")
                raw_boundary = event.get("boundary")
                trigger = event.get("trigger")
                if not isinstance(raw_summary, str) or not raw_summary.strip():
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行压缩摘要不合法")
                if (
                    isinstance(raw_boundary, bool)
                    or not isinstance(raw_boundary, int)
                    or raw_boundary < self.compaction_boundary
                    or raw_boundary > len(raw_messages)
                ):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行压缩边界不合法")
                if trigger not in ("manual", "auto"):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行压缩触发方式不合法")
                self.compaction_summary = raw_summary.strip()
                self.compaction_boundary = raw_boundary
                self.compaction_count += 1
                self._reset_prompt_snapshots()
            elif kind == "llm/call" and event.get("status") == "ok":
                dur = _optional_nonneg_int(event.get("duration_ms"))
                if dur is not None and usage_history and usage_history[-1].duration_ms is None:
                    last = usage_history[-1]
                    call_model = event.get("model")
                    call_purpose = event.get("purpose")
                    call_at = event.get("at")
                    usage_history[-1] = UsageSample(
                        prompt_tokens=last.prompt_tokens,
                        completion_tokens=last.completion_tokens,
                        total_tokens=last.total_tokens,
                        cached_tokens=last.cached_tokens,
                        reasoning_tokens=last.reasoning_tokens,
                        duration_ms=dur,
                        ttft_ms=_optional_nonneg_int(event.get("ttft_ms")),
                        generation_ms=_optional_nonneg_int(event.get("generation_ms")),
                        model=call_model if isinstance(call_model, str) else last.model,
                        purpose=call_purpose if isinstance(call_purpose, str) else last.purpose,
                        at=last.at or (call_at if isinstance(call_at, str) else None),
                        cache_reported=last.cache_reported,
                        cache_observed_prompt_tokens=last.cache_observed_prompt_tokens,
                        cache_write_tokens=last.cache_write_tokens,
                        cache_write_5m_tokens=last.cache_write_5m_tokens,
                        cache_write_1h_tokens=last.cache_write_1h_tokens,
                        cache_write_observed_prompt_tokens=last.cache_write_observed_prompt_tokens,
                    )
            elif kind == "tool/executed":
                call_id = event.get("call_id")
                dur = _optional_nonneg_int(event.get("duration_ms"))
                if isinstance(call_id, str) and call_id and dur is not None:
                    self.tool_durations_ms[call_id] = dur
            elif kind == "turn/claim":
                raw_turn_id = event.get("turn_id")
                if isinstance(raw_turn_id, str) and raw_turn_id:
                    raw_request_id = event.get("request_id")
                    raw_preview = event.get("user_preview")
                    raw_started_at = event.get("started_at")
                    raw_pid = event.get("pid")
                    self.active_turn_claim = TurnClaim(
                        turn_id=raw_turn_id,
                        request_id=raw_request_id if isinstance(raw_request_id, str) else "",
                        user_preview=raw_preview if isinstance(raw_preview, str) else "",
                        started_at=raw_started_at if isinstance(raw_started_at, str) else "",
                        pid=raw_pid
                        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool)
                        else 0,
                    )
            elif kind == "turn/finish":
                finish_turn_id = event.get("turn_id")
                if (
                    self.active_turn_claim is not None
                    and isinstance(finish_turn_id, str)
                    and finish_turn_id
                    and self.active_turn_claim.turn_id == finish_turn_id
                ):
                    self.active_turn_claim = None
            elif kind == "turn/completed":
                timing = event.get("timing_ms")
                if isinstance(timing, dict):
                    active = _optional_nonneg_int(timing.get("active"))
                    if active is not None:
                        self.active_ms += active
                        self.has_turn_timing = True
            elif kind == "sandbox/mode":
                try:
                    sandbox = SandboxMode(event.get("mode"))
                except ValueError as exc:
                    raise SessionError(
                        f"会话文件损坏：{path} 第 {line_no} 行沙箱模式不合法"
                    ) from exc
                self.permission = replace(self.permission, sandbox=sandbox)
            elif kind == "approval/policy":
                try:
                    policy = ApprovalPolicy(event.get("policy"))
                except ValueError as exc:
                    raise SessionError(
                        f"会话文件损坏：{path} 第 {line_no} 行审批策略不合法"
                    ) from exc
                self.permission = replace(self.permission, approval=policy)
            elif kind == "permission/isolation":
                strict = event.get("strict")
                network = event.get("network")
                if not isinstance(strict, bool) or network not in ("deny", "allow"):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行隔离策略不合法")
                self.permission = replace(
                    self.permission,
                    strict_isolation=strict,
                    network_mode=cast(Literal["deny", "allow"], network),
                )
            elif kind == "permission/preset":
                preset_name = event.get("preset")
                if not isinstance(preset_name, str):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行预设名不合法")
                try:
                    PermissionState.from_preset(preset_name)
                except ValueError as exc:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行预设名不合法") from exc
            elif kind in ("identity/user", "identity/agent"):
                raw_name = event.get("name")
                if not isinstance(raw_name, str):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行名称不合法")
                try:
                    name = normalize_display_name(raw_name, "名称")
                except ValueError as exc:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行名称不合法") from exc
                if kind == "identity/user":
                    self.user_name = name
                else:
                    self.agent_name = name
            elif kind == "session/archive":
                self.archived = bool(event.get("archived", True))
            elif kind == "session/title":
                raw_title = event.get("title")
                if not isinstance(raw_title, str):
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行标题不合法")
                try:
                    self.title = normalize_session_title(raw_title)
                except ValueError as exc:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行标题不合法") from exc
            elif kind == "feedback":
                raw_idx = event.get("raw_index")
                rating = event.get("rating")
                if (
                    isinstance(raw_idx, int)
                    and not isinstance(raw_idx, bool)
                    and raw_idx >= 0
                    and isinstance(rating, str)
                ):
                    if rating in ("up", "down"):
                        feedback[raw_idx] = rating
                    elif rating == "":
                        feedback.pop(raw_idx, None)
            elif kind == "goal":
                try:
                    self.goal = GoalState.from_dict(event.get("goal"))
                except ValueError as exc:
                    raise SessionError(
                        f"会话文件损坏：{path} 第 {line_no} 行目标不合法：{exc}"
                    ) from exc
            elif kind == "goal/cleared":
                self.goal = None
            elif kind == "todos":
                try:
                    self.todos = parse_todos(event.get("todos"))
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
            elif kind in ("session/model", "session/branch_model"):
                raw_model = event.get("model")
                if raw_model is None:
                    parsed_model = None
                elif isinstance(raw_model, str):
                    try:
                        parsed_model = normalize_model_name(raw_model, "模型名")
                    except ValueError as exc:
                        raise SessionError(
                            f"会话文件损坏：{path} 第 {line_no} 行模型名不合法"
                        ) from exc
                else:
                    raise SessionError(f"会话文件损坏：{path} 第 {line_no} 行模型名不合法")
                if kind == "session/branch_model":
                    self.branch_model = parsed_model
                else:
                    self.model = parsed_model
            elif kind == "session/effort":
                raw_effort = event.get("effort")
                known = raw_effort == "auto" or raw_effort in REASONING_EFFORTS
                self.reasoning_effort = raw_effort if known else None
            elif kind == "session/suggest":
                raw_suggest = event.get("enabled")
                self.suggest_next = raw_suggest if isinstance(raw_suggest, bool) else None
            elif kind == "subagent/started":
                if isinstance(event.get("child_id"), str):
                    subagents[event["child_id"]] = {**event, "status": "unknown"}
            elif kind == "subagent/completed":
                if isinstance(event.get("child_id"), str):
                    subagents[event["child_id"]] = event
                raw_usage = event.get("usage")
                if isinstance(raw_usage, dict):
                    try:
                        self.sub_prompt += int(raw_usage.get("prompt_tokens", 0))
                        self.sub_completion += int(raw_usage.get("completion_tokens", 0))
                        self.sub_total += int(raw_usage.get("total_tokens", 0))
                        self.sub_cached += int(raw_usage.get("cached_tokens", 0))
                        self.sub_cache_observed += _cache_observed_tokens(raw_usage)
                        self.sub_reasoning += int(raw_usage.get("reasoning_tokens", 0))
                    except (TypeError, ValueError) as exc:
                        raise SessionError(
                            f"会话文件损坏：{path} 第 {line_no} 行子代理用量格式不对"
                        ) from exc
            elif isinstance(kind, str) and (
                kind.startswith("branch/") or kind == "worktree/applied"
            ):
                usage_delta = _apply_branch_event_to_projection(subagents, kind, event)
                if usage_delta is not None:
                    self.sub_prompt += usage_delta.prompt_tokens
                    self.sub_completion += usage_delta.completion_tokens
                    self.sub_total += usage_delta.total_tokens
                    self.sub_cached += usage_delta.cached_tokens
                    self.sub_cache_observed += usage_delta.observed_cache_prompt_tokens
                    self.sub_reasoning += usage_delta.reasoning_tokens
        self.line_count = line_no

    def validate_meta(
        self, path: Path
    ) -> tuple[str, str, str | None, str | None, str | None, int, str | None]:
        meta = self.meta
        if meta is None:
            raise SessionError(f"会话文件缺少 meta 记录：{path}")
        created_at = meta.get("created_at")
        cwd = meta.get("cwd")
        if not isinstance(created_at, str) or not isinstance(cwd, str):
            raise SessionError(f"会话文件 meta 记录不完整：{path}")
        remote = meta.get("remote")
        if remote is not None and not isinstance(remote, str):
            raise SessionError(f"会话文件 meta 记录的 remote 不合法：{path}")
        parent_id: str | None = None
        root_id: str | None = None
        depth = 0
        label: str | None = None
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
        return created_at, cwd, remote, parent_id, root_id, depth, label

    def build_session(
        self,
        *,
        session_id: str,
        store: SessionStore,
        path: Path,
        synced_offset: int,
    ) -> Session:
        created_at, cwd, remote, parent_id, root_id, depth, label = self.validate_meta(path)
        raw_count = len(self.raw_messages)
        if self.compaction_summary is not None:
            messages = [
                checkpoint_message(self.compaction_summary),
                *self.raw_messages[self.compaction_boundary :],
            ]
        else:
            messages = list(self.raw_messages)
        loaded = Session(
            environment_snapshot=self.environment_snapshot,
            instructions_snapshot=self.instructions_snapshot,
            persona_snapshot=self.persona_snapshot,
            notified_instructions_hash=self.notified_instructions_hash,
            notified_instructions_text=self.notified_instructions_text,
            notified_persona_hash=self.notified_persona_hash,
            notified_persona_text=self.notified_persona_text,
            permission_prompt_snapshot=self.permission_prompt_snapshot,
            notified_permission=self.notified_permission,
            id=session_id,
            created_at=created_at,
            cwd=cwd,
            remote=remote,
            title=self.title,
            archived=self.archived,
            messages=messages,
            usage=TokenUsage(
                prompt_tokens=self.prompt_tokens,
                completion_tokens=self.completion_tokens,
                total_tokens=self.total_tokens,
                cached_tokens=self.cached_tokens,
                reasoning_tokens=self.reasoning_tokens,
                cache_reported=any(s.cache_reported for s in self.usage_history),
                cache_observed_prompt_tokens=sum(
                    s.observed_cache_prompt_tokens for s in self.usage_history
                ),
                cache_write_tokens=(
                    sum(
                        s.cache_write_tokens
                        for s in self.usage_history
                        if s.cache_write_tokens is not None
                    )
                    if any(s.cache_write_tokens is not None for s in self.usage_history)
                    else None
                ),
                cache_write_5m_tokens=(
                    sum(
                        s.cache_write_5m_tokens
                        for s in self.usage_history
                        if s.cache_write_5m_tokens is not None
                    )
                    if any(s.cache_write_5m_tokens is not None for s in self.usage_history)
                    else None
                ),
                cache_write_1h_tokens=(
                    sum(
                        s.cache_write_1h_tokens
                        for s in self.usage_history
                        if s.cache_write_1h_tokens is not None
                    )
                    if any(s.cache_write_1h_tokens is not None for s in self.usage_history)
                    else None
                ),
                cache_write_observed_prompt_tokens=sum(
                    (
                        s.cache_write_observed_prompt_tokens
                        if s.cache_write_observed_prompt_tokens is not None
                        else (max(s.prompt_tokens, 0) if s.cache_write_tokens is not None else 0)
                    )
                    for s in self.usage_history
                ),
            ),
            usage_history=list(self.usage_history),
            step_usage_indices=dict(self.step_usage_indices),
            message_timestamps=dict(self.message_timestamps),
            tool_durations_ms=dict(self.tool_durations_ms),
            active_ms=self.active_ms,
            has_turn_timing=self.has_turn_timing,
            _pending_main_usage_idx=self.pending_main_usage_idx,
            permission=self.permission,
            goal=self.goal,
            todos=list(self.todos),
            approval_rules=list(self.approval_rules),
            checkpoints=list(self.checkpoints),
            feedback=dict(self.feedback),
            user_name=self.user_name,
            agent_name=self.agent_name,
            parent_id=parent_id,
            root_id=root_id,
            depth=depth,
            label=label,
            model=self.model,
            branch_model=self.branch_model,
            reasoning_effort=self.reasoning_effort,
            suggest_next=self.suggest_next,
            subagent_usage=TokenUsage(
                prompt_tokens=self.sub_prompt,
                completion_tokens=self.sub_completion,
                total_tokens=self.sub_total,
                cached_tokens=self.sub_cached,
                cache_observed_prompt_tokens=self.sub_cache_observed,
                reasoning_tokens=self.sub_reasoning,
            ),
            subagents=dict(self.subagents),
            raw_message_count=raw_count,
            compaction_boundary=self.compaction_boundary,
            compaction_summary=self.compaction_summary,
            compaction_count=self.compaction_count,
            active_turn_claim=self.active_turn_claim,
            store=store,
            path=path,
        )
        loaded.synced_offset = synced_offset
        return loaded

    def to_index_entry(self, fp: FileFingerprint, path: Path) -> _IndexEntry:
        created_at, cwd, remote, parent_id, _, _, _ = self.validate_meta(path)
        return _IndexEntry(
            **_index_fp_fields(fp),
            valid=True,
            is_child=parent_id is not None,
            created_at=created_at,
            cwd=cwd,
            remote=remote,
            title=self.title,
            archived=self.archived,
            raw_message_count=len(self.raw_messages),
            compaction_boundary=self.compaction_boundary,
            has_compaction=self.compaction_summary is not None,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.total_tokens,
            cached_tokens=self.cached_tokens,
            reasoning_tokens=self.reasoning_tokens,
            cache_observed_prompt_tokens=sum(
                sample.observed_cache_prompt_tokens for sample in self.usage_history
            ),
            has_run=self.has_run,
            last_run_at=self.last_run_at,
        )


@dataclass(slots=True)
class _CachedSession:
    """进程内 LRU 会话缓存：记录日志指纹、尾部签名与已重放状态，支持增量续播。"""

    fp: FileFingerprint
    synced_offset: int
    tail_sig: bytes
    state: _ReplayState


def _index_fp_fields(fp: FileFingerprint) -> dict[str, Any]:
    """把日志指纹展开为 ``_IndexEntry`` 的元数据字段。"""
    return {
        "mtime_ns": fp.mtime_ns,
        "size": fp.size,
        "ino": fp.ino,
        "manifest_mtime_ns": fp.manifest_mtime_ns,
        "manifest_size": fp.manifest_size,
        "manifest_ino": fp.manifest_ino,
    }


def _apply_fp_to_entry(entry: _IndexEntry, fp: FileFingerprint) -> None:
    """把最新日志指纹写回索引条目（封存只改物理布局，摘要内容不变）。"""
    entry.mtime_ns = fp.mtime_ns
    entry.size = fp.size
    entry.ino = fp.ino
    entry.manifest_mtime_ns = fp.manifest_mtime_ns
    entry.manifest_size = fp.manifest_size
    entry.manifest_ino = fp.manifest_ino


def _apply_index_event(entry: _IndexEntry, event: dict[str, Any]) -> bool:
    """按全量扫描的同套语义把单条事件并入摘要索引（用于从清单摘要继续扫描尾部）。"""
    kind = event.get("type")
    if not isinstance(kind, str):
        return False
    if _is_run_event_kind(kind, event):
        entry.has_run = True
        ts = _parse_iso_timestamp(event.get("at"))
        if ts is not None and (entry.last_run_at is None or ts > entry.last_run_at):
            entry.last_run_at = ts
    if kind == "meta":
        created_at = event.get("created_at")
        cwd = event.get("cwd")
        remote = event.get("remote")
        if (
            not isinstance(created_at, str)
            or not isinstance(cwd, str)
            or (remote is not None and not isinstance(remote, str))
        ):
            return False
        raw_parent = event.get("parent_id")
        is_child = False
        if raw_parent is not None:
            if not isinstance(raw_parent, str) or not SESSION_ID_PATTERN.fullmatch(raw_parent):
                return False
            is_child = True
        entry.created_at = created_at
        entry.cwd = cwd
        entry.remote = remote
        entry.is_child = is_child
        return True
    if kind == "message":
        msg = event.get("message")
        if not isinstance(msg, dict) or "role" not in msg:
            return False
        entry.raw_message_count += 1
        return True
    if kind == "usage":
        try:
            entry.prompt_tokens += int(event.get("prompt_tokens", 0))
            entry.completion_tokens += int(event.get("completion_tokens", 0))
            entry.total_tokens += int(event.get("total_tokens", 0))
            entry.cached_tokens += int(event.get("cached_tokens", 0))
            entry.reasoning_tokens += int(event.get("reasoning_tokens", 0))
            entry.cache_observed_prompt_tokens += _cache_observed_tokens(event)
        except (TypeError, ValueError):
            return False
        return True
    if kind == "compaction":
        raw_summary = event.get("summary")
        raw_boundary = event.get("boundary")
        trigger = event.get("trigger")
        if (
            not isinstance(raw_summary, str)
            or not raw_summary.strip()
            or isinstance(raw_boundary, bool)
            or not isinstance(raw_boundary, int)
            or raw_boundary < entry.compaction_boundary
            or raw_boundary > entry.raw_message_count
            or trigger not in ("manual", "auto")
        ):
            return False
        entry.compaction_boundary = raw_boundary
        entry.has_compaction = True
        return True
    if kind == "session/archive":
        entry.archived = bool(event.get("archived", True))
        return True
    if kind == "session/title":
        raw_title = event.get("title")
        if not isinstance(raw_title, str):
            return False
        try:
            entry.title = normalize_session_title(raw_title)
        except ValueError:
            return False
        return True
    return True


def _apply_index_tail(entry: _IndexEntry, lines: Iterator[bytes]) -> bool:
    """把摘要覆盖偏移之后的尾部行并入条目；遇到异常行返回 False 以回退全量扫描。"""
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False
        if not isinstance(event, dict) or "type" not in event:
            return False
        if not _apply_index_event(entry, event):
            return False
    return True


def _scan_index_entry(log: SessionLog, session_id: str, fp: FileFingerprint) -> _IndexEntry:
    """快速扫描单个会话日志生成摘要索引条目：优先复用清单摘要，仅扫描尾部。"""

    def invalid() -> _IndexEntry:
        return _IndexEntry(**_index_fp_fields(fp), valid=False)

    summary = log.read_summary(session_id, _INDEX_SUMMARY_KEY, version=_INDEX_SUMMARY_VERSION)
    if summary is not None:
        base = _IndexEntry.from_dict(summary.data)
        if base is not None and base.valid and base.created_at and base.cwd:
            _apply_fp_to_entry(base, fp)
            if base.is_child:
                return base
            try:
                tail_ok = _apply_index_tail(
                    base, log.iter_lines_from(session_id, summary.covered_bytes)
                )
            except (OSError, StorageError):
                tail_ok = False
            if tail_ok:
                return base

    try:
        line_iter = log.iter_lines(session_id)
        # 先探查首条非空行：绝大多数子代理会话第一行即为带 parent_id 的 meta，可直接跳过余下数 MB
        first_nonempty: bytes | None = None
        for raw_line in line_iter:
            stripped = raw_line.strip()
            if stripped:
                first_nonempty = stripped
                break
    except OSError:
        return invalid()
    if first_nonempty is None:
        return invalid()
    try:
        first_ev = json.loads(first_nonempty)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return invalid()
    if not isinstance(first_ev, dict) or "type" not in first_ev:
        return invalid()
    if first_ev.get("type") == "meta" and first_ev.get("parent_id") is not None:
        raw_parent = first_ev.get("parent_id")
        if isinstance(raw_parent, str) and SESSION_ID_PATTERN.fullmatch(raw_parent):
            return _IndexEntry(
                **_index_fp_fields(fp),
                valid=True,
                is_child=True,
                created_at=str(first_ev.get("created_at", "")),
                cwd=str(first_ev.get("cwd", "")),
                remote=first_ev.get("remote") if isinstance(first_ev.get("remote"), str) else None,
            )

    # 根会话：仅解析影响摘要与合法性的行，高频大体积的普通 message / 遥测行快速计数跳过
    meta: dict[str, Any] | None = None
    title: str | None = None
    archived = False
    raw_message_count = 0
    compaction_boundary = 0
    has_compaction = False
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    cached_tokens = 0
    cache_observed_prompt_tokens = 0
    reasoning_tokens = 0
    has_run = False
    last_run_at: float | None = None
    loads = json.loads

    def _all_lines() -> Iterator[bytes]:
        if first_nonempty is not None:
            yield first_nonempty
        yield from line_iter

    for raw_line in _all_lines():
        line = raw_line.strip()
        if not line:
            continue
        if (
            line.startswith((b'{"type": "message"', b'{"type":"message"'))
            and line.endswith(b"}")
            and (b'"message": {' in line or b'"message":{' in line)
            and b'"role":' in line
        ):
            run_ts = _extract_fast_at_timestamp(line)
            if run_ts is not None or b'"at"' not in line:
                raw_message_count += 1
                has_run = True
                if run_ts is not None and (last_run_at is None or run_ts > last_run_at):
                    last_run_at = run_ts
                continue
        if line.startswith(_FAST_SKIP_PREFIXES) and line.endswith(b"}"):
            if line.startswith(_TOOL_EXECUTED_PREFIXES):
                run_ts = _extract_fast_at_timestamp(line)
                if run_ts is not None or b'"at"' not in line:
                    has_run = True
                    if run_ts is not None and (last_run_at is None or run_ts > last_run_at):
                        last_run_at = run_ts
                    continue
            else:
                continue
        try:
            event = loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return invalid()
        if not isinstance(event, dict) or "type" not in event:
            return invalid()
        kind = event.get("type")
        if _is_run_event_kind(kind, event):
            has_run = True
            run_ts = _parse_iso_timestamp(event.get("at"))
            if run_ts is not None and (last_run_at is None or run_ts > last_run_at):
                last_run_at = run_ts
        if kind == "meta":
            meta = event
        elif kind == "message":
            msg = event.get("message")
            if not isinstance(msg, dict) or "role" not in msg:
                return invalid()
            raw_message_count += 1
        elif kind == "usage":
            try:
                prompt_tokens += int(event.get("prompt_tokens", 0))
                completion_tokens += int(event.get("completion_tokens", 0))
                total_tokens += int(event.get("total_tokens", 0))
                cached_tokens += int(event.get("cached_tokens", 0))
                reasoning_tokens += int(event.get("reasoning_tokens", 0))
                cache_observed_prompt_tokens += _cache_observed_tokens(event)
            except (TypeError, ValueError):
                return invalid()
        elif kind == "compaction":
            raw_summary = event.get("summary")
            raw_boundary = event.get("boundary")
            trigger = event.get("trigger")
            if (
                not isinstance(raw_summary, str)
                or not raw_summary.strip()
                or isinstance(raw_boundary, bool)
                or not isinstance(raw_boundary, int)
                or raw_boundary < compaction_boundary
                or raw_boundary > raw_message_count
                or trigger not in ("manual", "auto")
            ):
                return invalid()
            compaction_boundary = raw_boundary
            has_compaction = True
        elif kind == "session/archive":
            archived = bool(event.get("archived", True))
        elif kind == "session/title":
            raw_title = event.get("title")
            if not isinstance(raw_title, str):
                return invalid()
            try:
                title = normalize_session_title(raw_title)
            except ValueError:
                return invalid()

    if meta is None:
        return invalid()
    created_at = meta.get("created_at")
    cwd = meta.get("cwd")
    remote = meta.get("remote")
    if (
        not isinstance(created_at, str)
        or not isinstance(cwd, str)
        or (remote is not None and not isinstance(remote, str))
    ):
        return invalid()
    raw_parent = meta.get("parent_id")
    is_child = False
    if raw_parent is not None:
        if not isinstance(raw_parent, str) or not SESSION_ID_PATTERN.fullmatch(raw_parent):
            return invalid()
        is_child = True
    return _IndexEntry(
        **_index_fp_fields(fp),
        valid=True,
        is_child=is_child,
        created_at=created_at,
        cwd=cwd,
        remote=remote,
        title=title,
        archived=archived,
        raw_message_count=raw_message_count,
        compaction_boundary=compaction_boundary,
        has_compaction=has_compaction,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
        reasoning_tokens=reasoning_tokens,
        cache_observed_prompt_tokens=cache_observed_prompt_tokens,
        has_run=has_run,
        last_run_at=last_run_at,
    )


class SessionStore:
    """会话文件的读写入口。所有会话都放在同一个目录下。

    内建两级缓存以加速多会话切换与列表展示：
    1. 摘要索引（内存 + ~/.xsgent/cache 持久化 JSON），按 (mtime_ns, size, ino) 校验新鲜度；
    2. 进程内 LRU 完整会话缓存，命中时零解析克隆返回，文件仅尾部追加时增量续播新增字节。
    """

    def __init__(
        self,
        directory: Path | None = None,
        *,
        compression: str | None = None,
        seal_bytes: int | None = None,
        seal_hard_bytes: int | None = None,
    ) -> None:
        # 不传目录就用默认目录；测试可以传临时目录
        self.directory = directory if directory is not None else default_sessions_dir()
        self._log: SessionLog = LocalSessionLog(
            self.directory,
            compression=compression,
            seal_bytes=seal_bytes,
            seal_hard_bytes=seal_hard_bytes,
        )
        self._lock = threading.RLock()
        self._index: dict[str, _IndexEntry] = {}
        self._index_loaded = False
        self._session_cache: OrderedDict[str, _CachedSession] = OrderedDict()

    def _index_cache_path(self) -> Path:
        raw = os.fsencode(str(self.directory))
        digest = hashlib.sha256(raw).hexdigest()[:16]
        return xsgent_home() / "cache" / f"sessions-index-{digest}.json"

    def _load_disk_index_locked(self) -> None:
        if self._index_loaded:
            return
        self._index_loaded = True
        cache_path = self._index_cache_path()
        try:
            payload = json.loads(cache_path.read_bytes())
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict) or payload.get("v") != _INDEX_SCHEMA_VERSION:
            return
        entries = payload.get("entries")
        if not isinstance(entries, dict):
            return
        for sid, raw in entries.items():
            if isinstance(sid, str):
                entry = _IndexEntry.from_dict(raw)
                if entry is not None:
                    self._index.setdefault(sid, entry)

    def _save_disk_index(self, snapshot: dict[str, dict[str, Any]]) -> None:
        cache_path = self._index_cache_path()
        data = json.dumps(
            {"v": _INDEX_SCHEMA_VERSION, "entries": snapshot},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_path.with_name(
                f".{cache_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            )
            try:
                tmp_path.write_bytes(data)
                os.replace(tmp_path, cache_path)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _put_session_cache_locked(self, session_id: str, item: _CachedSession) -> None:
        self._session_cache[session_id] = item
        self._session_cache.move_to_end(session_id)
        while len(self._session_cache) > _SESSION_CACHE_MAX:
            self._session_cache.popitem(last=False)

    def invalidate_cache(self, session_id: str | None = None) -> None:
        """清除内存缓存（测试或外部强制刷新用）。"""
        with self._lock:
            if session_id is None:
                self._index.clear()
                self._index_loaded = False
                self._session_cache.clear()
            else:
                self._index.pop(session_id, None)
                self._session_cache.pop(session_id, None)

    def path_for(self, session_id: str) -> Path:
        """根据会话 id 算活跃明文文件路径，并拒绝不合法的 id（防止路径穿越）。"""
        self._check_session_id(session_id)
        return self._log.active_path(session_id)

    @staticmethod
    def _check_session_id(session_id: str) -> None:
        if not SESSION_ID_PATTERN.fullmatch(session_id):
            raise SessionError(f"会话 id 不合法：{session_id!r}")

    # ---- 存储适配层转接：上层只读逻辑明文流，不直接碰文件 -------------------------

    def exists(self, session_id: str) -> bool:
        """会话日志是否存在。"""
        self._check_session_id(session_id)
        return self._log.exists(session_id)

    def fingerprint(self, session_id: str) -> FileFingerprint | None:
        """会话日志磁盘指纹（活跃段 + 封存清单）；不存在返回 None。"""
        self._check_session_id(session_id)
        return self._log.fingerprint(session_id)

    def logical_size(self, session_id: str) -> int:
        """逻辑明文流总字节数（跨封存段与活跃段）。"""
        self._check_session_id(session_id)
        return self._log.logical_size(session_id)

    def iter_lines(self, session_id: str) -> Iterator[bytes]:
        """按逻辑明文流逐行产出完整事件字节（不含换行符）。"""
        self._check_session_id(session_id)
        return self._log.iter_lines(session_id)

    def read_delta(self, session_id: str, offset: int, tail_sig: bytes) -> IncrementalRead:
        """校验后续读完整事件行。若日志已替换，返回从零开始的完整数据。"""
        self._check_session_id(session_id)
        try:
            delta = self._log.read_incremental(session_id, offset, tail_sig)
            if delta is not None:
                return delta
            data, end = self._log.read_all(session_id)
            return IncrementalRead(data=data, offset=end, tail_sig=data[-TAIL_SIG_BYTES:])
        except (OSError, StorageError) as exc:
            raise SessionError(f"无法读取会话日志 {session_id}：{exc}") from exc

    def read_events(self, session_id: str) -> list[dict[str, Any]]:
        """读取并解析整条会话日志（容错跳过非法行与非事件行）。

        同一会话内重复的 event_id 只保留首条；没有 event_id 的旧记录全部保留，
        不按相同时间戳去重。
        """
        events: list[dict[str, Any]] = []
        seen_event_ids: set[str] = set()
        try:
            for raw in self.iter_lines(session_id):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict) and "type" in obj:
                    eid = obj.get("event_id")
                    if isinstance(eid, str) and eid:
                        if eid in seen_event_ids:
                            continue
                        seen_event_ids.add(eid)
                    events.append(obj)
        except OSError:
            return []
        except StorageError as exc:
            raise SessionError(f"无法读取会话日志 {session_id}：{exc}") from exc
        return events

    def export_plaintext(self, session_id: str) -> str:
        """导出整条会话日志为明文 JSONL 文本（审计/脱敏打包用）。"""
        self._check_session_id(session_id)
        try:
            return self._log.export_plaintext(session_id)
        except StorageError as exc:
            raise SessionError(f"无法读取会话日志 {session_id}：{exc}") from exc

    def list_log_files(self) -> list[tuple[str, FileFingerprint]]:
        """列出目录内全部会话日志及其指纹（供用量扫描等目录级读取）。"""
        return self._log.list_files()

    # ---- 封存压缩维护（回合结束 / 长回合中途 / CLI） ------------------------------

    def seal_if_needed(
        self,
        session_id: str,
        *,
        force: bool = False,
        blocking: bool | None = None,
        extra_summaries: dict[str, dict[str, Any]] | None = None,
    ) -> SealResult:
        """活跃段完整行达到阈值时封存为压缩段，并把摘要快照写入清单。"""
        return self._seal_with_summary(
            session_id,
            force=force,
            blocking=blocking,
            extra_summaries=extra_summaries,
            allow_scan=bool(force or blocking),
        )

    def _summary_for_seal(
        self, session_id: str, fp_before: FileFingerprint, *, allow_scan: bool
    ) -> dict[str, Any] | None:
        """为封存准备索引摘要：只在索引条目与当前指纹一致时携带，避免写入过期摘要。"""
        with self._lock:
            entry = self._index.get(session_id)
        if entry is None or not entry.valid or not entry.matches_fingerprint(fp_before):
            if not allow_scan:
                return None
            try:
                entry = _scan_index_entry(self._log, session_id, fp_before)
            except StorageError:
                return None
            if not entry.valid:
                return None
            with self._lock:
                self._index[session_id] = entry
        if not entry.matches_fingerprint(fp_before):
            return None
        try:
            covered = self._log.logical_size(session_id)
        except StorageError:
            return None
        return {
            _INDEX_SUMMARY_KEY: {
                "v": _INDEX_SUMMARY_VERSION,
                "covered_bytes": covered,
                "data": entry.to_dict(),
            }
        }

    def _seal_with_summary(
        self,
        session_id: str,
        *,
        force: bool,
        blocking: bool | None,
        extra_summaries: dict[str, dict[str, Any]] | None,
        allow_scan: bool,
    ) -> SealResult:
        self._check_session_id(session_id)
        try:
            fp_before = self._log.fingerprint(session_id)
        except StorageError as exc:
            raise SessionError(f"会话日志损坏：{exc}") from exc
        updates: dict[str, dict[str, Any]] = {}
        used_index_summary = False
        if fp_before is not None:
            index_summary = self._summary_for_seal(session_id, fp_before, allow_scan=allow_scan)
            if index_summary:
                updates.update(index_summary)
                used_index_summary = True
        if extra_summaries:
            updates.update(extra_summaries)
        try:
            result = self._log.seal_if_needed(
                session_id,
                force=force,
                blocking=blocking,
                summaries=updates or None,
            )
        except StorageError as exc:
            raise SessionError(f"封存会话 {session_id} 失败：{exc}") from exc
        if result.status in ("sealed", "trimmed"):
            with self._lock:
                entry = self._index.get(session_id)
                if (
                    result.status == "sealed"
                    and used_index_summary
                    and entry is not None
                    and fp_before is not None
                    and entry.matches_fingerprint(fp_before)
                ):
                    try:
                        fp_after = self._log.fingerprint(session_id)
                    except StorageError:
                        fp_after = None
                    if fp_after is not None:
                        _apply_fp_to_entry(entry, fp_after)
                    else:
                        self._index.pop(session_id, None)
                else:
                    self._index.pop(session_id, None)
        return result

    def seal_if_massive(self, session_id: str) -> SealResult | None:
        """活跃文件达到硬阈值时尝试强制封存；未达阈值返回 None。"""
        self._check_session_id(session_id)
        try:
            fp_before = self._log.fingerprint(session_id)
        except StorageError as exc:
            raise SessionError(f"会话日志损坏：{exc}") from exc
        if fp_before is None:
            return None
        summary: dict[str, Any] | None = None
        with self._lock:
            entry = self._index.get(session_id)
        if entry is not None and entry.valid and entry.matches_fingerprint(fp_before):
            summary = self._summary_for_seal(session_id, fp_before, allow_scan=False)
        try:
            result = self._log.seal_if_massive(session_id, summaries=summary)
        except StorageError as exc:
            raise SessionError(f"封存会话 {session_id} 失败：{exc}") from exc
        if result is None:
            return None
        if result.status in ("sealed", "trimmed"):
            with self._lock:
                entry = self._index.get(session_id)
                if (
                    result.status == "sealed"
                    and summary is not None
                    and entry is not None
                    and entry.matches_fingerprint(fp_before)
                ):
                    try:
                        fp_after = self._log.fingerprint(session_id)
                    except StorageError:
                        fp_after = None
                    if fp_after is not None:
                        _apply_fp_to_entry(entry, fp_after)
                    else:
                        self._index.pop(session_id, None)
                else:
                    self._index.pop(session_id, None)
        return result

    def decompress_session(self, session_id: str) -> int:
        """把会话日志合并回单一明文 JSONL（删除封存段），返回明文总字节数。"""
        self._check_session_id(session_id)
        try:
            size = self._log.decompress(session_id)
        except StorageError as exc:
            raise SessionError(f"解压会话 {session_id} 失败：{exc}") from exc
        self.invalidate_cache(session_id)
        return size

    def verify_session(self, session_id: str) -> list[str]:
        """校验会话封存段完整性，返回问题列表。"""
        self._check_session_id(session_id)
        return self._log.verify(session_id)

    def append_event(
        self, session_id: str, event: dict[str, Any], *, token: str | None = None
    ) -> None:
        """把一个事件作为一行 JSON 追加到会话文件末尾，并标上写入者（by）。

        整行用一次 O_APPEND 写入：多个进程同时追加时各自的行不会互相截断、交错。
        """
        path = self.path_for(session_id)
        stamped = {**event, "by": writer_identity()}
        if token is not None:  # 写入的会话对象：据此区分“自己写的”和“别处写的”
            stamped["w"] = token
        try:
            result = self._log.append(session_id, stamped)
        except (OSError, StorageError) as exc:
            raise SessionError(f"无法写入会话文件 {path}：{exc}") from exc

        # 若无其他进程在期间插写，原地推进内存索引条目，免去下次列会话重读文件
        fp_after = result.fingerprint
        if fp_after is not None:
            with self._lock:
                existing = self._index.get(session_id)
                if existing is not None:
                    if (
                        existing.ino == fp_after.ino
                        and existing.manifest_mtime_ns == fp_after.manifest_mtime_ns
                        and existing.manifest_size == fp_after.manifest_size
                        and existing.size + result.line_bytes == fp_after.size
                        and existing.apply_event(stamped, event_mtime=fp_after.mtime)
                    ):
                        existing.size = fp_after.size
                        existing.mtime_ns = fp_after.mtime_ns
                    else:
                        self._index.pop(session_id, None)

    def read_external_changes(self, session: Session) -> ExternalChange | None:
        """读出 session.synced_offset 之后、不是本进程写的事件，汇总成改动摘要。"""
        try:
            size = self._log.logical_size(session.id)
            if size <= session.synced_offset:
                return None
            chunk, end = self._log.read_from(session.id, session.synced_offset)
        except (OSError, StorageError):
            return None
        session.synced_offset = end
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        foreign: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("w") != session.writer_token:
                foreign.append(event)
        return ExternalChange.from_events(foreign) if foreign else None

    def lease_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.lock"

    def is_lease_held(self, session_id: str) -> bool:
        """非阻塞探测会话租约锁是否正被他处持有；绝不创建、截断或删除现有锁文件。"""
        path = self.lease_path(session_id)
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return False
        except OSError:
            return False
        try:
            if not _try_lock(fd):
                return True
            _unlock(fd)
            return False
        finally:
            os.close(fd)

    def acquire_lease(self, session: Session, activity: str = "回合") -> SessionLease:
        """取得会话的独占租约（跨进程）：同一会话同一时间只允许一处在跑回合。

        已被别的进程持有时抛 SessionBusyError，消息里说明是谁、从什么时候开始。
        进程退出时操作系统自动释放锁，不会留下死锁。
        """
        lease = SessionLease.acquire(self.lease_path(session.id), activity)
        if self.is_deleted(session.id):
            lease.release()
            raise SessionError("会话已删除")
        return lease

    def is_deleted(self, session_id: str) -> bool:
        self._check_session_id(session_id)
        return self._log.is_deleted(session_id)

    def delete_session(self, session_id: str) -> None:
        """Delete a standalone session log without touching its workspace."""
        self._check_session_id(session_id)
        with SessionLease.acquire(self.lease_path(session_id), "删除会话"):
            try:
                expected = self._log.fingerprint(session_id)
                if not self.is_deleted(session_id):
                    session = self.load(session_id)
                    if session.parent_id or session.subagents or session.root_id:
                        raise SessionError("暂不支持删除关联分支的会话")
                    for other_id, _ in self._log.list_files(strict=True):
                        if other_id == session_id:
                            continue
                        lines = self._log.iter_lines(other_id)
                        try:
                            first = json.loads(next(lines))
                        finally:
                            lines.close()
                        if not isinstance(first, dict) or first.get("type") != "meta":
                            raise SessionError("无法核查其他会话的分支关系")
                        if (
                            first.get("parent_id") == session_id
                            or first.get("root_id") == session_id
                        ):
                            raise SessionError("暂不支持删除关联分支的会话")
                self._log.delete_confirmed(session_id, expected)
            except (OSError, StorageError, StopIteration, ValueError) as exc:
                if self.is_deleted(session_id):
                    raise SessionError(
                        "会话已禁止打开，但日志物理清理未完成；可使用相同 ID 重试"
                    ) from exc
                raise SessionError(f"无法删除会话：{exc}") from exc
            finally:
                if self.is_deleted(session_id):
                    self.invalidate_cache(session_id)

    def create(
        self,
        cwd: Path,
        *,
        parent_id: str | None = None,
        root_id: str | None = None,
        depth: int = 0,
        label: str | None = None,
        remote: str | None = None,
        session_id: str | None = None,
        cwd_text: str | None = None,
    ) -> Session:
        """创建一个新会话，写入 meta 行，返回 Session 对象。

        传入 parent_id 时创建子会话：meta 额外记录 parent_id / root_id / depth / label。
        """
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionError(f"无法创建会话目录 {self.directory}：{exc}") from exc
        if parent_id is not None and self.is_deleted(parent_id):
            raise SessionError("父会话已删除")
        if (
            session_id is not None
            and SESSION_ID_PATTERN.fullmatch(session_id)
            and not self._log.exists(session_id)
            and not self._log.is_deleted(session_id)
        ):
            resolved_id = session_id
        else:
            resolved_id = _new_session_id()
            while self._log.exists(resolved_id) or self._log.is_deleted(
                resolved_id
            ):  # 极小概率撞 id，重新生成
                resolved_id = _new_session_id()
        session_id = resolved_id
        # 本地时区的 ISO 时间，带时区偏移
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        path = self.path_for(session_id)
        stored_cwd = cwd_text if cwd_text is not None else str(cwd)
        session = Session(
            id=session_id,
            created_at=created_at,
            cwd=stored_cwd,
            remote=remote,
            store=self,
            path=path,
            parent_id=parent_id,
            root_id=root_id,
            depth=depth,
            label=label,
        )
        from xsgent.agent.telemetry import harness_fingerprint

        fp = harness_fingerprint()
        meta_event: dict[str, Any] = {
            "type": "meta",
            "version": 1,  # 文件格式版本，方便以后升级
            "id": session_id,
            "created_at": created_at,
            "cwd": stored_cwd,
            "xsgent_version": fp["xsgent_version"],
            "harness_git_sha": fp["harness_git_sha"],
        }
        if fp.get("harness_artifact_sha256"):
            meta_event["harness_artifact_sha256"] = fp["harness_artifact_sha256"]
        if remote is not None:
            meta_event["remote"] = remote
        if parent_id is not None:
            meta_event["parent_id"] = parent_id
            meta_event["root_id"] = root_id if root_id is not None else parent_id
            meta_event["depth"] = depth
            if label is not None:
                meta_event["label"] = label
        self.append_event(session_id, meta_event, token=session.writer_token)
        created_fp = self._log.fingerprint(session_id)
        session.synced_offset = self._log.logical_size(session_id)
        if created_fp is not None:
            with self._lock:
                self._index[session_id] = _IndexEntry(
                    **_index_fp_fields(created_fp),
                    valid=True,
                    is_child=parent_id is not None,
                    created_at=created_at,
                    cwd=str(cwd),
                    remote=remote,
                )
        return session

    def discard_if_blank(self, session: Session) -> bool:
        """会话没有任何内容（没发过消息）时删掉它的文件，返回是否删除。

        以磁盘上的内容为准再判断一次：别的进程（TUI / Web）可能已经往这个会话写过消息。
        子代理会话不在这里处理。
        """
        if session.parent_id is not None or not session.is_blank:
            return False
        try:
            on_disk = self.load(session.id)
        except SessionError:
            return False
        if not on_disk.is_blank:
            return False
        try:
            self._log.delete(session.id)
            self.lease_path(session.id).unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("删除空会话 %s 失败：%s", session.id, exc)
            return False
        self.invalidate_cache(session.id)
        _log.info("删除空会话 %s", session.id)
        return True

    def list_sessions(
        self,
        *,
        include_archived: bool = False,
        since_mtime: float | None = None,
        include_temp: bool = False,
    ) -> list[SessionSummary]:
        """列出所有能读取的会话，按最近使用时间倒序；损坏的文件跳过。

        默认跳过位于系统临时目录（如 /tmp）下的本机会话，避免评测/临时工作区污染会话列表；
        需要时传 ``include_temp=True``。
        """
        if not self.directory.is_dir():
            return []
        disk_files = self._log.list_files()

        with self._lock:
            self._load_disk_index_locked()
            cached_snapshot = dict(self._index)

        seen_ids: set[str] = set()
        to_scan: list[tuple[str, FileFingerprint]] = []
        fresh_entries: dict[str, tuple[_IndexEntry, float]] = {}

        for sid, fp in disk_files:
            seen_ids.add(sid)
            if since_mtime is not None and fp.mtime < since_mtime:
                continue
            cached = cached_snapshot.get(sid)
            if cached is not None and cached.matches_fingerprint(fp):
                fresh_entries[sid] = (cached, fp.mtime)
            else:
                to_scan.append((sid, fp))

        scanned: dict[str, _IndexEntry] = {}
        for sid, fp in to_scan:
            try:
                entry = _scan_index_entry(self._log, sid, fp)
            except StorageError as exc:
                _log.warning("扫描会话 %s 失败：%s", sid, exc)
                entry = _IndexEntry(**_index_fp_fields(fp), valid=False)
            scanned[sid] = entry
            fresh_entries[sid] = (entry, fp.mtime)

        dirty = bool(scanned)
        disk_payload: dict[str, dict[str, Any]] | None = None
        with self._lock:
            if scanned:
                self._index.update(scanned)
            stale_ids = [sid for sid in self._index if sid not in seen_ids]
            if stale_ids:
                for sid in stale_ids:
                    self._index.pop(sid, None)
                    self._session_cache.pop(sid, None)
                dirty = True
            if dirty:
                disk_payload = {sid: item.to_dict() for sid, item in self._index.items()}

        if disk_payload is not None:
            self._save_disk_index(disk_payload)

        local_tz = datetime.now().astimezone().tzinfo
        summaries: list[SessionSummary] = []
        for sid, (entry, modified_at) in fresh_entries.items():
            if not entry.valid or entry.is_child:
                continue
            if not include_temp and entry.remote is None and is_temp_workspace(entry.cwd):
                continue
            if entry.archived and not include_archived:
                continue
            summaries.append(entry.to_summary(sid, modified_at, tz=local_tz))

        summaries.sort(key=lambda summary: summary.modified_at, reverse=True)
        return summaries

    def list_ids(self) -> list[str]:
        """只列会话 id（按最近使用时间倒序）：只读目录项，不解析 JSONL 内容。"""
        if not self.directory.is_dir():
            return []
        return self._log.list_ids()

    def latest(self, cwd: Path | None = None, *, remote: str | None = None) -> SessionSummary:
        """找最近使用的会话；给了 cwd 就只找创建时机器与工作目录都相同的会话。"""
        summaries = self.list_sessions(include_temp=cwd is not None and is_temp_workspace(cwd))
        if cwd is not None:
            wanted = f"{remote}{cwd}" if remote is not None else str(_resolve_path_cached(str(cwd)))
            summaries = [summary for summary in summaries if summary.workspace_key == wanted]
        if not summaries:
            where = f"（工作目录 {cwd}）" if cwd is not None else ""
            raise SessionError(f"没有可恢复的会话{where}")
        return summaries[0]

    def load(self, session_id: str) -> Session:
        """从会话日志恢复会话；文件不存在或内容损坏时抛 SessionError。"""
        path = self.path_for(session_id)
        try:
            fp = self._log.fingerprint(session_id)
        except StorageError as exc:
            raise SessionError(f"会话日志损坏：{exc}") from exc
        if fp is None or not self._log.exists(session_id):
            self.invalidate_cache(session_id)
            raise SessionError(f"会话不存在：{session_id}")

        with self._lock:
            cached = self._session_cache.get(session_id)
            if cached is not None and cached.fp.matches(fp):
                self._session_cache.move_to_end(session_id)
                return cached.state.build_session(
                    session_id=session_id,
                    store=self,
                    path=path,
                    synced_offset=cached.synced_offset,
                )

        # 增量续播快路径：从已同步逻辑偏移续读，校验尾部签名后只解析新增完整行
        if cached is not None and cached.synced_offset > 0:
            try:
                incremental = self._log.read_incremental(
                    session_id, cached.synced_offset, cached.tail_sig
                )
            except StorageError as exc:
                raise SessionError(f"会话日志损坏：{exc}") from exc
            if incremental is not None:
                state = cached.state.clone()
                if incremental.data:
                    state.apply_bytes(incremental.data, path)
                loaded = state.build_session(
                    session_id=session_id,
                    store=self,
                    path=path,
                    synced_offset=incremental.offset,
                )
                index_entry = state.to_index_entry(fp, path)
                with self._lock:
                    self._put_session_cache_locked(
                        session_id,
                        _CachedSession(
                            fp=fp,
                            synced_offset=incremental.offset,
                            tail_sig=incremental.tail_sig,
                            state=state,
                        ),
                    )
                    self._index[session_id] = index_entry
                return loaded

        # 冷加载：单次二进制读取 + 字节行直接 json.loads
        try:
            chunk, synced_offset = self._log.read_all(session_id)
        except (OSError, StorageError) as exc:
            raise SessionError(f"无法读取会话文件 {path}：{exc}") from exc

        state = _ReplayState()
        state.apply_bytes(chunk, path)
        loaded = state.build_session(
            session_id=session_id,
            store=self,
            path=path,
            synced_offset=synced_offset,
        )
        index_entry = state.to_index_entry(fp, path)
        tail_sig = chunk[-_TAIL_SIG_BYTES:] if synced_offset > 0 else b""
        with self._lock:
            self._put_session_cache_locked(
                session_id,
                _CachedSession(
                    fp=fp,
                    synced_offset=synced_offset,
                    tail_sig=tail_sig,
                    state=state,
                ),
            )
            self._index[session_id] = index_entry
        return loaded


def _find_branch_row_key(subagents: dict[str, dict[str, Any]], branch_id: str) -> str | None:
    if branch_id in subagents:
        return branch_id
    for key, row in subagents.items():
        if row.get("branch_id") == branch_id or row.get("label") == branch_id:
            return key
    return None


def _apply_branch_event_to_projection(
    subagents: dict[str, dict[str, Any]],
    event_type: str,
    payload: dict[str, Any],
) -> TokenUsage | None:
    """把 branch/* 事件增量投影到 session.subagents（别名 session.branches）。"""
    if event_type == "worktree/applied":
        wt = payload.get("worktree_id")
        if wt and payload.get("ok") is True and payload.get("check_only") is False:
            for item in subagents.values():
                if item.get("worktree_id") == wt:
                    item["worktree_state"] = "applied"
        return None
    if event_type == "branch/received":
        sources = payload.get("sources")
        for source in sources if isinstance(sources, list) else ():
            if (
                isinstance(source, dict)
                and isinstance(source.get("branch_id"), str)
                and (received := _find_branch_row_key(subagents, source["branch_id"]))
            ):
                subagents[received]["received_step"] = payload.get("step")
                subagents[received]["received_turn"] = payload.get("turn_id")
        return None
    if event_type == "branch/signal":
        _apply_branch_signal_event(subagents, payload)
        return None
    bid = payload.get("branch_id")
    if not isinstance(bid, str) or not bid:
        return None
    if event_type == "branch/spawned":
        child_id = str(payload.get("child_id") or bid)
        parent = str(payload.get("parent") or "trunk")
        parent_id = _find_branch_row_key(subagents, parent) if parent != "trunk" else None
        subagents[child_id] = {
            **payload,
            "child_id": child_id,
            "branch_id": bid,
            "label": bid,
            "spawn_turn": payload.get("turn_id"),
            "parent_id": parent_id,
            "depth": subagents[parent_id].get("depth", 1) + 1 if parent_id else 1,
            "status": str(payload.get("state") or "running"),
            "stale": False,
            "stale_reason": None,
            "signals_emitted": 0,
            "signals_received": 0,
        }
        return None
    child_id = str(payload.get("child_id") or "")
    key = child_id if child_id in subagents else _find_branch_row_key(subagents, bid)
    if key is None:
        return None
    row = dict(subagents[key])
    if event_type in ("branch/usage", "branch/completed"):
        if event_type == "branch/completed":
            row["status"] = str(payload.get("status") or "completed")
        elif payload.get("model") and not row.get("response_model"):
            row["model"] = payload["model"]
        if payload.get("error"):
            row["error"] = str(payload["error"])
        if payload.get("turns") is not None:
            row["turns"] = payload["turns"]
        raw_usage = payload.get("usage")
        delta: TokenUsage | None = None
        if isinstance(raw_usage, dict):
            prev_raw = row.get("usage")
            prev: dict[str, Any] = prev_raw if isinstance(prev_raw, dict) else {}
            np = _optional_nonneg_int(raw_usage.get("prompt_tokens")) or 0
            nc = _optional_nonneg_int(raw_usage.get("completion_tokens")) or 0
            nt = _optional_nonneg_int(raw_usage.get("total_tokens")) or 0
            nca = _optional_nonneg_int(raw_usage.get("cached_tokens")) or 0
            nr = _optional_nonneg_int(raw_usage.get("reasoning_tokens")) or 0
            pp = _optional_nonneg_int(prev.get("prompt_tokens")) or 0
            pc = _optional_nonneg_int(prev.get("completion_tokens")) or 0
            pt = _optional_nonneg_int(prev.get("total_tokens")) or 0
            pca = _optional_nonneg_int(prev.get("cached_tokens")) or 0
            pr = _optional_nonneg_int(prev.get("reasoning_tokens")) or 0
            if nt > pt or np > pp or nc > pc or nca > pca or nr > pr:
                delta = TokenUsage(
                    prompt_tokens=max(0, np - pp),
                    completion_tokens=max(0, nc - pc),
                    total_tokens=max(0, nt - pt),
                    cached_tokens=max(0, nca - pca),
                    cache_observed_prompt_tokens=max(
                        0, _cache_observed_tokens(raw_usage) - _cache_observed_tokens(prev)
                    ),
                    reasoning_tokens=max(0, nr - pr),
                )
            row["usage"] = {
                "prompt_tokens": max(np, pp),
                "completion_tokens": max(nc, pc),
                "total_tokens": max(nt, pt),
                "cached_tokens": max(nca, pca),
                "cache_observed_prompt_tokens": max(
                    _cache_observed_tokens(raw_usage), _cache_observed_tokens(prev)
                ),
                "reasoning_tokens": max(nr, pr),
            }
        subagents[key] = row
        return delta
    if event_type == "branch/model":
        if payload.get("model"):
            row["model"] = payload["model"]
        row["response_model"] = payload.get("response_model")
    elif event_type == "branch/started":
        row["status"] = "running"
        row["turns"] = payload.get("turns")
        row.pop("received_step", None)
        row.pop("received_turn", None)
        row.pop("response_model", None)
        row.pop("error", None)
    elif event_type == "branch/resumed":
        row.pop("error", None)
        row["status"] = str(payload.get("state") or "queued")
    elif event_type == "branch/stopped":
        row["status"] = str(payload.get("status") or "cancelled")
        if payload.get("reason"):
            row["error"] = str(payload["reason"])
    elif event_type == "branch/blocked":
        row["status"] = "blocked"
        if payload.get("reason"):
            row["error"] = str(payload["reason"])
    elif event_type == "branch/stale":
        row["stale"] = True
        row["stale_reason"] = str(payload.get("reason") or "")
        if payload.get("action") == "auto_stop":
            row["status"] = "pruned"
    elif event_type == "branch/injected":
        row["signals_received"] = int(row.get("signals_received") or 0) + 1
    elif event_type == "branch/signal":
        # branch/signal 按 source_branch 统计，在下面统一处理
        pass
    elif event_type == "branch/reviewed":
        row["last_review_approved"] = bool(payload.get("approve"))
    subagents[key] = row
    return None


def _apply_branch_signal_event(
    subagents: dict[str, dict[str, Any]], payload: dict[str, Any]
) -> None:
    src = payload.get("source_branch")
    if not isinstance(src, str) or not src or src == "trunk":
        return
    key = _find_branch_row_key(subagents, src)
    if key is None:
        return
    row = dict(subagents[key])
    row["signals_emitted"] = int(row.get("signals_emitted") or 0) + 1
    subagents[key] = row


def create_child_session(
    parent: Session,
    *,
    label: str | None = None,
    session_id: str | None = None,
    sandbox_cap: SandboxMode | None = None,
) -> Session:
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
            session_id=session_id,
        )
    else:
        resolved_id = (
            session_id
            if (session_id is not None and SESSION_ID_PATTERN.fullmatch(session_id))
            else f"{parent.id}-sub-{secrets.token_hex(3)}"
        )
        child = Session(
            id=resolved_id,
            created_at=_now_iso(),
            cwd=parent.cwd,
            remote=parent.remote,
            parent_id=parent.id,
            root_id=root_id,
            depth=depth,
            label=label,
        )
    child.sandbox_cap = sandbox_cap
    # 继承父级当前权限快照（只相同、不更宽）；受 sandbox_cap 约束，避免先写宽权限再收紧
    child.set_permission_state(
        effective_child_permission(parent.permission, sandbox_cap=sandbox_cap)
    )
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


def _copy_session_uploads(source_id: str, target_id: str) -> None:
    """分支会话时把原会话的上传附件硬链接（跨分区则复制）到新会话目录。"""
    src_dir = xsgent_home() / "uploads" / source_id
    if not src_dir.is_dir():
        return
    dst_dir = xsgent_home() / "uploads" / target_id
    for entry in src_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        dst_dir.mkdir(parents=True, exist_ok=True)
        target = dst_dir / entry.name
        if target.exists():
            continue
        try:
            os.link(entry, target)
        except OSError:
            with contextlib.suppress(OSError):
                shutil.copy2(entry, target)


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
    fork.set_branch_model(source.branch_model)
    for idx, message in enumerate(history):
        raw_idx = source.raw_index_for(idx)
        msg_at = source.message_timestamp_for(raw_idx) if raw_idx is not None else None
        fork.append_message(message, at=msg_at)
    if source.store is not None:
        _copy_session_uploads(source.id, fork.id)
    base = source.title or source.id
    with contextlib.suppress(SessionError, ValueError):
        fork.set_title(f"⑂ {base}")
    return fork
