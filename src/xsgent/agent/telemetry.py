"""会话遥测与结构化执行元信息（设计 0010）。

本模块位于 L1 内核，只依赖标准库、`xsgent.llm` 与 `xsgent.status`：
- 封闭枚举：`TurnStatus`、`ToolStatus`、`ReasonCode`；
- 执行元信息：`CommandMeta`、`ToolExecMeta`、`HookExecRecord`、`LlmCallMeta`；
- 回合级时间总账：`TurnAccumulator`（严格 MECE 分桶 + 最大余数整数分摊）；
- 统计纯函数：`summarize_percentiles`、`latency_histogram`、`classify_tool_error_text`。
"""

from __future__ import annotations

import functools
import math
import re
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from xsgent.llm import TokenUsage
from xsgent.status import is_verify_command

SCHEMA_VERSION = 1
_MAX_TARGET_PATHS = 20


def _read_git_sha_from_dir(repo_root: Path) -> str | None:
    """轻量读取 .git/HEAD（兼容 worktree 的 gitdir 文件与 packed-refs），不依赖外部 git。"""
    dot_git = repo_root / ".git"
    if not dot_git.exists():
        return None
    git_dir = dot_git
    try:
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw.startswith("gitdir:"):
                return None
            target = raw.split(":", 1)[1].strip()
            git_dir = Path(target)
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None
        head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if not head:
            return None
        if head.startswith("ref:"):
            ref_name = head.split(":", 1)[1].strip()
            common_dir = git_dir
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                rel_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                if rel_common:
                    cand = Path(rel_common)
                    common_dir = cand if cand.is_absolute() else (git_dir / cand).resolve()
            for base in (git_dir, common_dir):
                ref_file = base / ref_name
                if ref_file.is_file():
                    sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if sha:
                        return sha[:7]
            packed = common_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref_name:
                        return parts[0][:7]
            return None
        return head[:7] if all(ch in "0123456789abcdefABCDEF" for ch in head[:7]) else None
    except OSError:
        return None


@functools.lru_cache(maxsize=1)
def _cached_harness_fingerprint() -> tuple[str, str | None, bool, str | None]:
    import hashlib
    import subprocess
    import sys

    from xsgent import __version__

    if getattr(sys, "frozen", False):
        return (__version__, None, False, None)
    parents = Path(__file__).resolve().parents
    repo_root = parents[3] if len(parents) > 3 else None
    sha = _read_git_sha_from_dir(repo_root) if repo_root is not None else None
    dirty = False
    src_hash: str | None = None
    if repo_root is not None and (repo_root / ".git").exists():
        from xsgent.agent.git_state import run_internal_git, run_internal_git_bytes

        try:
            st = run_internal_git(
                repo_root,
                "status",
                "--porcelain",
                "--",
                "src/",
                purpose="internal_query",
                timeout=3,
                disable_filters=True,
            )
            if st.returncode == 0 and st.stdout.strip():
                dirty = True
                diff = run_internal_git_bytes(
                    repo_root,
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "HEAD",
                    "--",
                    "src/",
                    purpose="internal_query",
                    timeout=5,
                    disable_filters=True,
                )
                if diff.returncode == 0:
                    h = hashlib.sha256()
                    h.update(st.stdout.encode("utf-8", errors="ignore"))
                    h.update(diff.stdout)
                    src_hash = h.hexdigest()[:12]
        except (OSError, subprocess.SubprocessError):
            pass
    return (__version__, sha, dirty, src_hash)


@functools.lru_cache(maxsize=1)
def _cached_wheel_identity() -> str | None:
    from xsgent.agent.evaluation_identity import (
        EvaluationIdentityError,
        installed_evaluation_dir,
        verify_installed_artifact,
    )

    if installed_evaluation_dir() is None:
        return None
    try:
        return verify_installed_artifact()
    except EvaluationIdentityError:
        return None


def harness_fingerprint() -> dict[str, Any]:
    """进程级缓存的 Harness 版本指纹（含 dirty 与源码 diff 哈希，返回副本防原地修改）。"""
    version, sha, dirty, src_hash = _cached_harness_fingerprint()
    fp = {
        "xsgent_version": version,
        "harness_git_sha": sha,
        "harness_dirty": dirty,
        "harness_source_hash": src_hash,
    }
    # Installed wheel identity is a content digest, never a fabricated commit.
    if sha is None:
        artifact = _cached_wheel_identity()
        if artifact is not None:
            fp["harness_artifact_sha256"] = artifact
    return fp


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
    UNKNOWN = "unknown"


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
    AUTO_REVIEW_DENY = "AUTO_REVIEW_DENY"
    AUTO_REVIEW_CANCELLED = "AUTO_REVIEW_CANCELLED"
    AUTO_REVIEW_UNAVAILABLE = "AUTO_REVIEW_UNAVAILABLE"
    PERMISSION_RULE_DENY = "PERMISSION_RULE_DENY"
    ASK_SKIPPED = "ASK_SKIPPED"
    ASK_CANCELLED = "ASK_CANCELLED"
    ASK_UNAVAILABLE = "ASK_UNAVAILABLE"
    ASK_LIMIT = "ASK_LIMIT"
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
    REMOTE_UNSTRUCTURED = "REMOTE_UNSTRUCTURED"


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
_ASSIGN_NAME_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_VAR_REF_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")
_GIT_FLAG_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_GIT_FLAG_NO_ARG = frozenset(
    {"--no-pager", "-P", "-p", "--paginate", "--bare", "--no-optional-locks"}
)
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

# 非零退出常属于正常语义或外层包装的命令（跨会话 RSI 失败聚类默认降噪）
BENIGN_NONZERO_PREFIXES = frozenset(
    {
        "ls",
        "grep",
        "rg",
        "egrep",
        "fgrep",
        "diff",
        "cmp",
        "test",
        "[",
        "which",
        "find",
        "stat",
        "timeout",
    }
)


def _consume_leading_assignment(text: str) -> tuple[str, str, str, str] | None:
    """消费开头一个 Shell 变量赋值（正确处理引号与 ``$(...)``，兼容被截断的预览）。

    返回 ``(var_name, value_inner, sep, rest)``；``sep`` 为 ``"inline"`` / ``"stmt"`` / ``"eof"``。
    """
    m = _ASSIGN_NAME_RE.match(text)
    if not m:
        return None
    name = m.group(1)
    i = m.end()
    n = len(text)
    quote: str | None = None
    paren_depth = 0
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(" and (i == m.end() or text[i - 1] == "$"):
            paren_depth += 1
            i += 1
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            i += 1
            continue
        if paren_depth == 0:
            if ch in (";", "\n"):
                raw_val = text[m.end() : i].strip()
                if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
                    raw_val = raw_val[1:-1]
                return name, raw_val, "stmt", text[i + 1 :].lstrip()
            if ch == "&" and i + 1 < n and text[i + 1] == "&":
                raw_val = text[m.end() : i].strip()
                if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
                    raw_val = raw_val[1:-1]
                return name, raw_val, "stmt", text[i + 2 :].lstrip()
            if ch.isspace():
                raw_val = text[m.end() : i].strip()
                if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
                    raw_val = raw_val[1:-1]
                return name, raw_val, "inline", text[i:].lstrip()
        i += 1
    # 末尾或未闭合引号（例如 160 字符截断后的 command_preview）
    raw_val = text[m.end() :].strip()
    if raw_val and raw_val[0] in ("'", '"'):
        raw_val = raw_val[1:-1] if len(raw_val) >= 2 and raw_val[-1] == raw_val[0] else raw_val[1:]
    return name, raw_val, "eof", ""


def _split_first_segment(text: str) -> str:
    """取首个管道/逻辑连接前的片段（忽略引号与 ``$(...)`` 内的分隔符）。"""
    quote: str | None = None
    paren_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            i += 1
            continue
        if paren_depth == 0 and ch in ("|", ";", "&", "\n"):
            return text[:i].strip()
        i += 1
    return text.strip()


def _git_subcommand(words: list[str]) -> str:
    """跳过 ``git -C <dir>`` / ``--no-pager`` 等全局选项，提取真正子命令。"""
    i = 1
    while i < len(words):
        tok = words[i]
        if tok in _GIT_FLAG_WITH_ARG:
            i += 2
            continue
        if any(tok.startswith(f"{flag}=") for flag in ("--git-dir", "--work-tree", "--namespace")):
            i += 1
            continue
        if tok in _GIT_FLAG_NO_ARG:
            i += 1
            continue
        if tok.startswith("-") or tok.startswith(("/", "<", ">", "$")):
            return "git"
        return f"git {tok}"
    return "git"


def extract_command_prefix(command: str) -> str:
    """提取用于统计分组的命令前缀（如 ``uv run pytest`` / ``cmake --build``）。

    即使命令含管道、`&&` 或前导变量赋值（如 ``SSH="ssh -o ..."; $SSH ...``），
    也会尽量提取首个真实主程序，专供遥测聚合使用，不用于审批记忆。
    """
    text = " ".join(command.split())
    aliases: dict[str, str] = {}
    while text:
        if text.startswith("sudo "):
            text = text[5:].lstrip()
            continue
        cd_m = _CD_STRIP_RE.match(text)
        if cd_m:
            text = text[cd_m.end() :].lstrip()
            continue
        # 剥离开头的 `set -e;` / `set +e;` / `set -euo pipefail &&` 等 Shell 选项声明
        set_m = re.match(r"^set\s+[-+][A-Za-z+\s]+(?:\s*;\s*|\s*&&\s*)", text)
        if set_m:
            text = text[set_m.end() :].lstrip()
            continue
        assign = _consume_leading_assignment(text)
        if assign is not None:
            name, val, sep, rest = assign
            if sep == "eof":
                # 整条命令只有赋值（或被截断的 `SSH="ssh -o ...`）：解析赋值内容
                if val.startswith("$("):
                    inner = val[2:].rstrip(")")
                    text = inner.strip()
                    continue
                if " " in val:
                    text = val
                    continue
                return ""
            if sep == "stmt" and val and not val.startswith("$("):
                alias_prog = val.split()[0].rsplit("/", 1)[-1]
                if (
                    alias_prog
                    and not alias_prog.startswith("-")
                    and not any(ch in alias_prog for ch in ("<", ">", "$", "="))
                ):
                    aliases[name] = alias_prog
            if not rest:
                return ""
            text = rest
            continue
        break
    if not text:
        return ""
    first = _split_first_segment(text)
    words = first.split()
    if not words:
        return ""
    # 跳过开头残留的选项/重定向/符号碎片（如 `-o`, `then` 等）
    idx = 0
    while idx < len(words):
        token = words[idx]
        if token.startswith("-") or token in ("{", "}", "(", ")", "!", "then", "do"):
            idx += 1
            continue
        break
    if idx >= len(words):
        return ""
    words = words[idx:]
    raw_prog = words[0]
    # 展开前导赋值定义过的变量命令（如 `SSH="ssh -o ..."; $SSH ...`）
    var_m = _VAR_REF_RE.match(raw_prog)
    if var_m and var_m.group(1) in aliases:
        prog = aliases[var_m.group(1)]
    else:
        prog = raw_prog.rsplit("/", 1)[-1]
    if (
        not prog
        or prog.startswith("-")
        or "=" in prog
        or any(ch in prog for ch in ("<", ">", "$", '"', "'"))
    ):
        return ""
    if prog == "git":
        return _git_subcommand(words)
    if prog == "uv" and len(words) >= 3 and words[1] == "run":
        sub = words[2].rsplit("/", 1)[-1]
        return f"uv run {sub}" if sub and not sub.startswith("-") else "uv run"
    if prog in ("python", "python3") and len(words) >= 3 and words[1] == "-m":
        return f"{prog} -m {words[2]}"
    if prog in ("python", "python3"):
        # 归并 `python3 - <<'PY'`、`python3 -c ...` 等脚本调用，避免产生 `python3 -` 噪声
        return prog
    if prog in _MULTI_WORD_PREFIXES and len(words) >= 2:
        arg1 = words[1]
        if arg1 != "-" and not arg1.startswith(("/", "<", ">", "$")):
            return f"{prog} {arg1}"
    return prog


def _is_dirty_prefix(text: str) -> bool:
    if not text or text.startswith("-"):
        return True
    parts = text.split()
    head = parts[0]
    if "=" in head or any(ch in head for ch in ("<", ">", "$", '"', "'")):
        return True
    if len(parts) == 2 and head in ("python", "python3") and parts[1] == "-":
        return True
    return len(parts) == 2 and head == "git" and parts[1] in ("-C", "-c")


def normalize_command_prefix(raw: object, command_preview: str = "") -> str:
    """清洗历史日志里残存的异常命令前缀（如 `-o`、`BatchMode=yes`、`python3 -`）。

    当存在 ``command_preview`` 且原前缀异常、或原预览以前导赋值/``set -e`` 开头时，
    会按新规则从 ``command_preview`` 重新提取。
    """
    text = str(raw or "").strip()
    preview = str(command_preview or "").strip()
    if preview and (
        _is_dirty_prefix(text)
        or text == "set"
        or bool(_ASSIGN_NAME_RE.match(preview))
        or preview.startswith("set ")
    ):
        cleaned = extract_command_prefix(preview)
        if cleaned:
            return cleaned
    if not text or text.startswith("-"):
        return ""
    parts = text.split()
    if "=" in parts[0] or any(ch in parts[0] for ch in ("<", ">", "$", '"', "'")):
        return ""
    if len(parts) == 2 and parts[0] in ("python", "python3") and parts[1] == "-":
        return parts[0]
    if len(parts) == 2 and parts[0] == "git" and parts[1] in ("-C", "-c"):
        return "git"
    return text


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
    output_compacted_chars: int = 0
    filter_pack: str | None = None
    filter_fallback_reason: str | None = None
    spill_ref: str | None = None
    masked_failure: str | None = None
    # 进程边界采集的测试执行事实（不从模型可见的压缩输出推导）。
    independent_test_executed: bool = False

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
            "output_compacted_chars": self.output_compacted_chars,
            "filter_pack": self.filter_pack,
            "filter_fallback_reason": self.filter_fallback_reason,
            "spill_ref": self.spill_ref,
            "masked_failure": self.masked_failure,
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
    ask_wait_ms: int = 0
    auto_review_verdict: str | None = None
    auto_review_decision: str | None = None
    review_wait_ms: int = 0
    cmd: CommandMeta | None = None
    skill_used: dict[str, Any] | None = None
    target_paths: list[str] = field(default_factory=list)
    edit_lines_added: int = 0
    edit_lines_removed: int = 0
    discovery: dict[str, Any] | None = None
    spill_ref: str | None = None
    read_meta: dict[str, Any] | None = None
    write_meta: dict[str, Any] | None = None
    verify_meta: dict[str, Any] | None = None
    changed_paths: list[str] = field(default_factory=list)
    dedup_source_call_id: str | None = None
    # 只在可信写入前校验明确失败时登记，不依据任意工具输出推断可安全重试。
    pre_mutation_failure: bool = False

    def add_target_path(self, path: str) -> None:
        """记录工具访问/修改的规范化 POSIX 相对路径（去重，最多保留 20 条）。"""
        norm = path.replace("\\", "/").strip()
        if norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm in self.target_paths or len(self.target_paths) >= _MAX_TARGET_PATHS:
            return
        self.target_paths.append(norm)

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
_PYTEST_FAIL_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:failed|errors?)\b.*\b(?:passed|failed|error|skipped|in\s+\d)",
    re.IGNORECASE,
)
_RUFF_FAIL_RE = re.compile(r"\bFound\s+([1-9]\d*)\s+errors?\b")
_PYRIGHT_FAIL_RE = re.compile(r"^\s*([1-9]\d*)\s+errors?,\s*\d+\s+warnings?", re.MULTILINE)
_CARGO_FAIL_RE = re.compile(r"test result:\s*FAILED\b")
_FAILED_HEADER_RE = re.compile(r"^=+\s*FAILURES\s*=+$", re.MULTILINE)


def detect_masked_verify_failure(command: str, output: str) -> str | None:
    """在退出码为 0 的验证命令输出中检测可能被管道掩盖的失败摘要。"""
    if not output or not is_verify_command(command):
        return None
    for label, pattern in (
        ("pytest", _PYTEST_FAIL_RE),
        ("pytest", _FAILED_HEADER_RE),
        ("ruff/mypy", _RUFF_FAIL_RE),
        ("pyright", _PYRIGHT_FAIL_RE),
        ("cargo", _CARGO_FAIL_RE),
    ):
        match = pattern.search(output)
        if match:
            snippet = " ".join(match.group(0).split())[:80]
            return f"{label}: {snippet}"
    return None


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
    if "自动评审不可用" in text:
        return ToolStatus.DENIED, ReasonCode.AUTO_REVIEW_UNAVAILABLE
    if "自动评审拒绝执行" in text:
        return ToolStatus.DENIED, ReasonCode.AUTO_REVIEW_DENY
    if "自动评审取消了" in text:
        return ToolStatus.DENIED, ReasonCode.AUTO_REVIEW_CANCELLED
    if ("sandbox_permissions" in text or "justification" in text) and any(
        k in text for k in ("必须成对", "不合法", "不能为空", "不能超过")
    ):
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
    if "还没有读过它" in text or "此前未读过它" in text:
        return ToolStatus.FAILED, ReasonCode.FILE_UNREAD_BEFORE_WRITE
    if (
        "在上次读取后被修改过" in text
        or "缺少完整内容摘要证据" in text
        or ("无法计算" in text and "的内容摘要，拒绝" in text)
    ):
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
    "context_assembly",
    "other",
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
    ask_wait_ms: int = 0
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
    approvals_remembered: int = 0
    approvals_denied: int = 0
    asks_asked: int = 0
    compactions: int = 0
    subagents_spawned: int = 0
    repeat_warnings: int = 0
    dedup_reads: int = 0
    interjections: int = 0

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
        key = bucket if bucket in self.harness_breakdown else "other"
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
            cache_observed_prompt_tokens=max(
                0,
                current.observed_cache_prompt_tokens
                - self.usage_start.observed_cache_prompt_tokens,
            ),
            reasoning_tokens=max(0, current.reasoning_tokens - self.usage_start.reasoning_tokens),
        )

    def timing_dict(self, *, wall_ms: int | None = None) -> dict[str, Any]:
        wall = ms_since(self.started_mono) if wall_ms is None else max(0, wall_ms)
        approval = min(wall, max(0, self.approval_wait_ms))
        ask = min(max(0, wall - approval), max(0, self.ask_wait_ms))
        active = max(0, wall - approval - ask)
        harness_total = sum(self.harness_breakdown.values())
        unaccounted = max(0, active - (self.llm_total_ms + self.tool_wall_ms + harness_total))
        return {
            "wall": wall,
            "active": active,
            "approval_wait": approval,
            "ask_wait": ask,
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
            "unaccounted": unaccounted,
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
            "approvals_remembered": self.approvals_remembered,
            "approvals_denied": self.approvals_denied,
            "asks_asked": self.asks_asked,
            "compactions": self.compactions,
            "subagents_spawned": self.subagents_spawned,
            "repeat_warnings": self.repeat_warnings,
            "dedup_reads": self.dedup_reads,
            "interjections": self.interjections,
        }


def usage_to_dict(usage: TokenUsage | None) -> dict[str, int]:
    if usage is None:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "cache_observed_prompt_tokens": 0,
        }
    out: dict[str, int] = {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cached_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "cache_observed_prompt_tokens": usage.observed_cache_prompt_tokens,
    }
    if usage.cache_write_tokens is not None:
        out["cache_write_tokens"] = usage.cache_write_tokens
        out["cache_write_observed_prompt_tokens"] = usage.observed_cache_write_prompt_tokens
    if usage.cache_write_5m_tokens is not None:
        out["cache_write_5m_tokens"] = usage.cache_write_5m_tokens
    if usage.cache_write_1h_tokens is not None:
        out["cache_write_1h_tokens"] = usage.cache_write_1h_tokens
    return out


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
