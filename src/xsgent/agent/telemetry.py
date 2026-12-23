"""会话遥测与结构化执行元信息（设计 0010）。

本模块位于 L1 内核，只依赖标准库、`xsgent.llm` 与 `xsgent.status`：
- 封闭枚举：`TurnStatus`、`ToolStatus`、`ReasonCode`；
- 执行元信息：`CommandMeta`、`ToolExecMeta`、`HookExecRecord`、`LlmCallMeta`；
- 回合级时间总账：`TurnAccumulator`（严格 MECE 分桶 + 最大余数整数分摊）；
- 统计纯函数：`summarize_percentiles`、`latency_histogram`、`classify_tool_error_text`。
"""

from __future__ import annotations

import math
import re
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from xsgent.llm import TokenUsage
from xsgent.status import is_verify_command

SCHEMA_VERSION = 1


class TurnStatus(StrEnum):
    """一个用户回合的终态。"""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"
    MAX_TURNS = "max_turns"
    REPEAT_STOP = "repeat_stop"
    HOOK_BLOCKED = "hook_blocked"
    COMPACTION_STALL = "compaction_stall"
    STRUCTURED_FAILED = "structured_failed"


class ToolStatus(StrEnum):
    """一次工具调用的终态。"""

    OK = "ok"
    DEDUP_HIT = "dedup_hit"
    FAILED = "failed"
    TIMEOUT = "timeout"
    DENIED = "denied"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


class ReasonCode(StrEnum):
    """统一的封闭结果/失败原因码，用于帕累托分析与 RSI 聚类。"""

    OK = "OK"
    READ_DEDUP_HIT = "READ_DEDUP_HIT"
    NONZERO_EXIT = "NONZERO_EXIT"
    COMMAND_TIMEOUT = "COMMAND_TIMEOUT"
    MCP_TIMEOUT = "MCP_TIMEOUT"
    SUBAGENT_TIMEOUT = "SUBAGENT_TIMEOUT"
    SANDBOX_DENIED = "SANDBOX_DENIED"
    SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"
    SANDBOX_RUNNER_FAILURE = "SANDBOX_RUNNER_FAILURE"
    APPROVAL_REJECTED = "APPROVAL_REJECTED"
    APPROVAL_CANCELLED = "APPROVAL_CANCELLED"
    APPROVAL_UNAVAILABLE = "APPROVAL_UNAVAILABLE"
    ESCALATION_INVALID = "ESCALATION_INVALID"
    HOOK_BLOCKED = "HOOK_BLOCKED"
    REPEAT_STOP = "REPEAT_STOP"
    INVALID_ARGS = "INVALID_ARGS"
    PATH_OUT_OF_BOUNDS = "PATH_OUT_OF_BOUNDS"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    FILE_UNREAD_BEFORE_WRITE = "FILE_UNREAD_BEFORE_WRITE"
    FILE_STALE_MTIME = "FILE_STALE_MTIME"
    EDIT_NOT_FOUND = "EDIT_NOT_FOUND"
    EDIT_NOT_UNIQUE = "EDIT_NOT_UNIQUE"
    MCP_DISCONNECTED = "MCP_DISCONNECTED"
    MCP_TOOL_ERROR = "MCP_TOOL_ERROR"
    SUBAGENT_LIMIT = "SUBAGENT_LIMIT"
    SUBAGENT_DEPTH = "SUBAGENT_DEPTH"
    SUBAGENT_UNKNOWN_ROLE = "SUBAGENT_UNKNOWN_ROLE"
    SUBAGENT_MODEL_UNAVAILABLE = "SUBAGENT_MODEL_UNAVAILABLE"
    SUBAGENT_WORKTREE_FAILED = "SUBAGENT_WORKTREE_FAILED"
    SUBAGENT_COMPACTION_STALL = "SUBAGENT_COMPACTION_STALL"
    SUBAGENT_FAILED = "SUBAGENT_FAILED"
    TOOL_EXCEPTION = "TOOL_EXCEPTION"
    CANCELLED = "CANCELLED"


def now_iso_ms() -> str:
    """本地时区 ISO-8601 时间戳，精确到毫秒，便于瀑布图毫秒级对齐。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def new_turn_id(seq: int | None = None) -> str:
    """生成一个可读的回合 id，例如 ``trn_003_a1b2``。"""
    suffix = secrets.token_hex(2)
    if seq is not None:
        return f"trn_{seq:03d}_{suffix}"
    return f"trn_{secrets.token_hex(4)}"


def new_batch_id(step: int, index: int) -> str:
    return f"b_{step:02d}_{index:02d}"


def ms_since(started_mono: float, now_mono: float | None = None) -> int:
    """单调时钟差转非负整数毫秒。"""
    end = time.monotonic() if now_mono is None else now_mono
    return max(0, round((end - started_mono) * 1000))


_CD_STRIP_RE = re.compile(r"^(?:\(?\s*cd\s+[^;&|]+(?:\s*&&\s*|\s*;\s*))")
_ENV_STRIP_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")
_MULTI_WORD_PREFIXES = frozenset(
    {
        "git",
        "cargo",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "pip",
        "docker",
        "kubectl",
        "go",
        "make",
        "cmake",
        "ctest",
        "meson",
        "ninja",
        "python",
        "python3",
        "pytest",
        "apt",
        "brew",
        "systemctl",
        "ffmpeg",
        "ffprobe",
    }
)


def extract_command_prefix(command: str) -> str:
    """提取用于统计分组的命令前缀（如 ``uv run pytest`` / ``cmake --build``）。

    即使命令含管道或 `&&`，也会尽量提取第一段主程序（剥离前导 `cd ... &&` / `env` / `sudo`），
    专供遥测聚合使用，不用于审批记忆。
    """
    text = " ".join(command.split())
    while text:
        if text.startswith("sudo "):
            text = text[5:].lstrip()
            continue
        env_m = _ENV_STRIP_RE.match(text)
        if env_m:
            text = text[env_m.end() :]
            continue
        cd_m = _CD_STRIP_RE.match(text)
        if cd_m:
            text = text[cd_m.end() :].lstrip()
            continue
        break
    if not text:
        return ""
    # 只取管道/逻辑连接前的主命令
    first = re.split(r"[|;&\n]", text, maxsplit=1)[0].strip()
    words = first.split()
    if not words:
        return ""
    prog = words[0].rsplit("/", 1)[-1]
    if prog == "uv" and len(words) >= 3 and words[1] == "run":
        sub = words[2].rsplit("/", 1)[-1]
        return f"uv run {sub}"
    if prog in ("python", "python3") and len(words) >= 3 and words[1] == "-m":
        return f"{prog} -m {words[2]}"
    if prog in _MULTI_WORD_PREFIXES and len(words) >= 2 and not words[1].startswith("/"):
        return f"{prog} {words[1]}"
    return prog


@dataclass
class CommandMeta:
    """单次 ``run_command`` 的结构化执行元信息。"""

    command_preview: str = ""
    command_prefix: str = ""
    is_verify: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    timeout_seconds: float | None = None
    background: bool = False
    job_id: str | None = None
    sandbox_mode: str = ""
    escalated: bool = False
    output_raw_chars: int = 0
    output_compacted: bool = False
    filter_pack: str | None = None
    spill_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_preview": self.command_preview,
            "command_prefix": self.command_prefix,
            "is_verify": self.is_verify,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "timeout_seconds": self.timeout_seconds,
            "background": self.background,
            "job_id": self.job_id,
            "sandbox_mode": self.sandbox_mode,
            "escalated": self.escalated,
            "output_raw_chars": self.output_raw_chars,
            "output_compacted": self.output_compacted,
            "filter_pack": self.filter_pack,
            "spill_ref": self.spill_ref,
        }


@dataclass
class HookExecRecord:
    """单个钩子命令的执行记录。"""

    event: str
    hook_name: str
    exit_code: int
    blocked: bool = False
    timed_out: bool = False
    duration_ms: int = 0
    output_chars: int = 0
    tool: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "event": self.event,
            "hook_name": self.hook_name,
            "exit_code": self.exit_code,
            "blocked": self.blocked,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "output_chars": self.output_chars,
        }
        if self.tool is not None:
            data["tool"] = self.tool
        return data


@dataclass
class ToolExecMeta:
    """挂载在 ``ToolContext`` 上的单次工具执行元信息容器。

    工具处理函数无需改动 ``-> str`` 返回签名，只需在执行过程中向该对象写入结构化字段。
    """

    status: ToolStatus = ToolStatus.OK
    reason_code: ReasonCode = ReasonCode.OK
    error_kind: str | None = None
    source: str = "builtin"
    syntax_error_detected: bool = False
    dedup_hit: bool = False
    approval_wait_ms: int = 0
    cmd: CommandMeta | None = None
    skill_used: dict[str, Any] | None = None

    def ensure_cmd(self, command: str, *, timeout_seconds: float | None = None) -> CommandMeta:
        if self.cmd is None:
            flat = " ".join(command.split())
            preview = flat if len(flat) <= 160 else flat[:159] + "…"
            self.cmd = CommandMeta(
                command_preview=preview,
                command_prefix=extract_command_prefix(command),
                is_verify=is_verify_command(command),
                timeout_seconds=timeout_seconds,
            )
        return self.cmd


_SYNTAX_ERROR_RE = re.compile(r"\[语法检查\]|发现语法错误|语法错误（第\s*\d+\s*行）")
_EXIT_CODE_RE = re.compile(r"退出码[：:]\s*(-?\d+)")


def has_syntax_error_note(text: str) -> bool:
    """判断 write_file / edit_file 返回中是否附带了即时语法错误提示。"""
    return bool(_SYNTAX_ERROR_RE.search(text))


def extract_exit_code(text: str) -> int | None:
    """从 run_command 返回文本中提取退出码（兼容旧会话文本回放）。"""
    match = _EXIT_CODE_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def classify_tool_error_text(tool_name: str, text: str) -> tuple[ToolStatus, ReasonCode]:
    """根据错误文本兜底推断 ``(ToolStatus, ReasonCode)``。"""
    if text.startswith("错误：[repeat-stop]"):
        return ToolStatus.BLOCKED, ReasonCode.REPEAT_STOP
    if "PreToolUse 钩子拦截" in text:
        return ToolStatus.BLOCKED, ReasonCode.HOOK_BLOCKED
    if "审批被拒绝" in text:
        return ToolStatus.DENIED, ReasonCode.APPROVAL_REJECTED
    if "审批被取消" in text:
        return ToolStatus.DENIED, ReasonCode.APPROVAL_CANCELLED
    if "审批通道不可用" in text:
        return ToolStatus.DENIED, ReasonCode.APPROVAL_UNAVAILABLE
    if (
        "sandbox_permissions" in text or "justification" in text
    ) and any(k in text for k in ("必须成对", "不合法", "不能为空", "不能超过")):
        return ToolStatus.DENIED, ReasonCode.ESCALATION_INVALID
    if "[sandbox: command-write-denied" in text or "[sandbox: file-write denied" in text:
        return ToolStatus.DENIED, ReasonCode.SANDBOX_DENIED
    if "[sandbox: unavailable" in text:
        return ToolStatus.DENIED, ReasonCode.SANDBOX_UNAVAILABLE
    if "沙箱启动失败" in text:
        return ToolStatus.DENIED, ReasonCode.SANDBOX_RUNNER_FAILURE
    if "命令执行超时" in text:
        return ToolStatus.TIMEOUT, ReasonCode.COMMAND_TIMEOUT
    if "MCP 工具" in text and "超时" in text:
        return ToolStatus.TIMEOUT, ReasonCode.MCP_TIMEOUT
    if "未连接" in text and "MCP 服务器" in text:
        return ToolStatus.FAILED, ReasonCode.MCP_DISCONNECTED
    if "MCP 工具" in text and "返回错误" in text:
        return ToolStatus.FAILED, ReasonCode.MCP_TOOL_ERROR
    if "SUBAGENT_TIMEOUT" in text:
        return ToolStatus.TIMEOUT, ReasonCode.SUBAGENT_TIMEOUT
    if "AGENT_LIMIT_REACHED" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_LIMIT
    if "SUBAGENT_DEPTH_EXCEEDED" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_DEPTH
    if "SUBAGENT_UNKNOWN_ROLE" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_UNKNOWN_ROLE
    if "SUBAGENT_MODEL_UNAVAILABLE" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_MODEL_UNAVAILABLE
    if "SUBAGENT_WORKTREE_FAILED" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_WORKTREE_FAILED
    if "SUBAGENT_COMPACTION_STALL" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_COMPACTION_STALL
    if "SUBAGENT_FAILED" in text:
        return ToolStatus.FAILED, ReasonCode.SUBAGENT_FAILED
    if "路径越界" in text:
        return ToolStatus.FAILED, ReasonCode.PATH_OUT_OF_BOUNDS
    if "文件不存在" in text:
        return ToolStatus.FAILED, ReasonCode.FILE_NOT_FOUND
    if "还没有读过它" in text:
        return ToolStatus.FAILED, ReasonCode.FILE_UNREAD_BEFORE_WRITE
    if "在上次读取后被修改过" in text:
        return ToolStatus.FAILED, ReasonCode.FILE_STALE_MTIME
    if "没有找到 old_string" in text:
        return ToolStatus.FAILED, ReasonCode.EDIT_NOT_FOUND
    if "old_string 在" in text and "匹配到" in text:
        return ToolStatus.FAILED, ReasonCode.EDIT_NOT_UNIQUE
    if "参数不合法" in text or "不是合法 JSON" in text or "必须是 JSON 对象" in text:
        return ToolStatus.FAILED, ReasonCode.INVALID_ARGS
    if tool_name == "run_command" and "退出码" in text:
        code = extract_exit_code(text)
        if code is not None and code != 0:
            return ToolStatus.FAILED, ReasonCode.NONZERO_EXIT
    if "执行异常" in text:
        return ToolStatus.FAILED, ReasonCode.TOOL_EXCEPTION
    return ToolStatus.FAILED, ReasonCode.TOOL_EXCEPTION


def allocate_proportional_ms(total_ms: int, weights: Sequence[int]) -> list[int]:
    """按权重使用最大余数法把 ``total_ms`` 分配成非负整数，严格满足 ``sum(out) == total_ms``。"""
    if not weights:
        return []
    total = max(0, total_ms)
    clean = [max(0, w) for w in weights]
    weight_sum = sum(clean)
    if weight_sum == 0:
        base, rem = divmod(total, len(clean))
        return [base + (1 if i < rem else 0) for i in range(len(clean))]
    exacts = [total * w / weight_sum for w in clean]
    floors = [math.floor(x) for x in exacts]
    remainder = total - sum(floors)
    order = sorted(range(len(clean)), key=lambda i: (exacts[i] - floors[i], clean[i]), reverse=True)
    for idx in order[:remainder]:
        floors[idx] += 1
    return floors


ACTIVITY_BUCKETS: tuple[str, ...] = (
    "reading",
    "searching",
    "editing",
    "executing",
    "verifying",
    "mcp",
    "delegating",
    "other",
)

HARNESS_BUCKETS: tuple[str, ...] = (
    "compaction",
    "goal_eval",
    "hooks",
    "instruction_cleaning",
    "checkpoint",
)


@dataclass
class TurnAccumulator:
    """单个回合的运行时间与计数累加器（仅存活在单次 ``Agent.run`` 内）。"""

    turn_id: str
    trigger: str
    agent: str
    model: str | None
    reasoning_effort: str | None
    started_mono: float = field(default_factory=time.monotonic)
    usage_start: TokenUsage = field(default_factory=TokenUsage)

    approval_wait_ms: int = 0
    llm_total_ms: int = 0
    llm_ttft_ms: int = 0
    llm_reasoning_ms: int = 0
    llm_generation_ms: int = 0
    llm_retry_ms: int = 0
    tool_wall_ms: int = 0
    tool_cumulative_ms: int = 0
    tool_by_activity: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(ACTIVITY_BUCKETS, 0)
    )
    harness_breakdown: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(HARNESS_BUCKETS, 0)
    )

    llm_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    command_calls: int = 0
    command_failures: int = 0
    command_timeouts: int = 0
    approvals_asked: int = 0
    approvals_denied: int = 0
    compactions: int = 0
    subagents_spawned: int = 0
    repeat_warnings: int = 0
    dedup_reads: int = 0

    def add_llm(
        self,
        *,
        duration_ms: int,
        ttft_ms: int | None,
        reasoning_ms: int,
        generation_ms: int,
        retry_backoff_ms: int = 0,
    ) -> None:
        self.llm_calls += 1
        self.llm_total_ms += max(0, duration_ms)
        if ttft_ms is not None:
            self.llm_ttft_ms += max(0, ttft_ms)
        self.llm_reasoning_ms += max(0, reasoning_ms)
        self.llm_generation_ms += max(0, generation_ms)
        self.llm_retry_ms += max(0, retry_backoff_ms)

    def add_harness(self, bucket: str, duration_ms: int) -> None:
        key = bucket if bucket in self.harness_breakdown else "hooks"
        self.harness_breakdown[key] += max(0, duration_ms)

    def add_tool_batch(
        self,
        batch_wall_ms: int,
        items: Sequence[tuple[str, int]],
    ) -> None:
        """记入一个并发/串行工具批次的墙钟耗时（扣除审批等待）并按权重分摊至活动桶。"""
        wall = max(0, batch_wall_ms)
        self.tool_wall_ms += wall
        if not items:
            return
        weights = [max(0, exec_ms) for _, exec_ms in items]
        self.tool_cumulative_ms += sum(weights)
        shares = allocate_proportional_ms(wall, weights)
        for (bucket, _), share in zip(items, shares, strict=True):
            key = bucket if bucket in self.tool_by_activity else "other"
            self.tool_by_activity[key] += share

    def usage_delta(self, current: TokenUsage) -> TokenUsage:
        return TokenUsage(
            prompt_tokens=max(0, current.prompt_tokens - self.usage_start.prompt_tokens),
            completion_tokens=max(
                0, current.completion_tokens - self.usage_start.completion_tokens
            ),
            total_tokens=max(0, current.total_tokens - self.usage_start.total_tokens),
            cached_tokens=max(0, current.cached_tokens - self.usage_start.cached_tokens),
            reasoning_tokens=max(0, current.reasoning_tokens - self.usage_start.reasoning_tokens),
        )

    def timing_dict(self, *, wall_ms: int | None = None) -> dict[str, Any]:
        wall = ms_since(self.started_mono) if wall_ms is None else max(0, wall_ms)
        approval = min(wall, max(0, self.approval_wait_ms))
        active = max(0, wall - approval)
        harness_total = sum(self.harness_breakdown.values())
        return {
            "wall": wall,
            "active": active,
            "approval_wait": approval,
            "llm_total": self.llm_total_ms,
            "llm_ttft": self.llm_ttft_ms,
            "llm_reasoning": self.llm_reasoning_ms,
            "llm_generation": self.llm_generation_ms,
            "llm_retry": self.llm_retry_ms,
            "tool_wall": self.tool_wall_ms,
            "tool_cumulative": self.tool_cumulative_ms,
            "tool_by_activity": dict(self.tool_by_activity),
            "harness_total": harness_total,
            "harness_breakdown": dict(self.harness_breakdown),
        }

    def counts_dict(self) -> dict[str, int]:
        return {
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "command_calls": self.command_calls,
            "command_failures": self.command_failures,
            "command_timeouts": self.command_timeouts,
            "approvals_asked": self.approvals_asked,
            "approvals_denied": self.approvals_denied,
            "compactions": self.compactions,
            "subagents_spawned": self.subagents_spawned,
            "repeat_warnings": self.repeat_warnings,
            "dedup_reads": self.dedup_reads,
        }


def usage_to_dict(usage: TokenUsage | None) -> dict[str, int]:
    if usage is None:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        }
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cached_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }


def summarize_percentiles(values: Sequence[int | float]) -> dict[str, int]:
    """计算整数毫秒的 min / p50 / p90 / p95 / max / avg；空列表返回全 0。"""
    if not values:
        return {"count": 0, "min": 0, "p50": 0, "p90": 0, "p95": 0, "max": 0, "avg": 0}
    ordered = sorted(max(0.0, float(v)) for v in values)
    n = len(ordered)

    def pct(p: float) -> int:
        if n == 1:
            return round(ordered[0])
        pos = p * (n - 1)
        lo = math.floor(pos)
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)

    return {
        "count": n,
        "min": round(ordered[0]),
        "p50": pct(0.50),
        "p90": pct(0.90),
        "p95": pct(0.95),
        "max": round(ordered[-1]),
        "avg": round(sum(ordered) / n),
    }


LATENCY_BUCKET_LABELS: tuple[str, ...] = (
    "<100ms",
    "0.1-1s",
    "1-5s",
    "5-30s",
    "30-120s",
    ">120s",
)


def latency_histogram(values_ms: Sequence[int | float]) -> dict[str, int]:
    """按固定延迟区间分桶统计次数。"""
    buckets = dict.fromkeys(LATENCY_BUCKET_LABELS, 0)
    for raw in values_ms:
        v = max(0.0, float(raw))
        if v < 100:
            buckets["<100ms"] += 1
        elif v < 1_000:
            buckets["0.1-1s"] += 1
        elif v < 5_000:
            buckets["1-5s"] += 1
        elif v < 30_000:
            buckets["5-30s"] += 1
        elif v < 120_000:
            buckets["30-120s"] += 1
        else:
            buckets[">120s"] += 1
    return buckets
