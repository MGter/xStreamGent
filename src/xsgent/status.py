"""任务活动状态内核：阶段、活动、计时、每步 token 与单行状态文本。

这里只做纯状态与纯文本格式化，不碰终端，也不依赖 agent / render / llm。
行模式渲染器、TUI、Web 状态栏都复用同一份状态快照：

- `StatusPhase`：旧的粗粒度阶段，保持向后兼容；
- `StatusActivity`：按工具/动作细分的活动（思考、生成、阅读、搜索、修改、执行、
  验证、委派、压缩、等待审批、等待回答），由 `activity_for_tool` 从工具名与参数映射；
- `StatusTracker`：单调时钟计时，审批或等待回答期间暂停并排除出耗时；记录本步的
  估算/真实上下行 token 与耗时；
- `activity_glyph` / `activity_frames` / `spinner_glyph`：按活动与帧号取动画字符，
  支持 ASCII 回退与无动画静态符号；
- `format_elapsed` / `format_status_line`：把快照变成纯文本。
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

# 每帧一个字符；10 Hz 刷新时刚好轮转一圈
SPINNER_UNICODE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_ASCII = "|/-\\"

# 活动详情（文件名、关键词、命令开头）最长保留多少个字符
DETAIL_MAX_CHARS = 32


class StatusPhase(StrEnum):
    """任务活动阶段（展示派生状态，不写入会话）。"""

    IDLE = "idle"
    THINKING = "thinking"  # 请求已发出，尚未输出可见正文
    RESPONDING = "responding"  # 正在输出正文文本
    TOOL_RUNNING = "tool_running"  # 工具执行中
    AWAITING_APPROVAL = "awaiting_approval"  # 阻塞在用户审批（暂停计时与动画）
    AWAITING_USER = "awaiting_user"  # 阻塞在交互式提问等待回答（暂停计时与动画）
    COMPACTING = "compacting"  # 压缩上下文
    EVALUATING = "evaluating"  # 评估长任务目标


class StatusActivity(StrEnum):
    """按工具/动作细分的活动种类（三端共用文案与动画）。"""

    IDLE = "idle"
    THINKING = "thinking"  # 请求已发出，还没有正文（推理模型附最新一行思考）
    RESPONDING = "responding"  # 正在输出正文
    READING = "reading"  # read_file、符号 / LSP 查询
    SEARCHING = "searching"  # grep、glob、list_dir、web_search、web_fetch
    EDITING = "editing"  # write_file、edit_file
    EXECUTING = "executing"  # run_command 及后台任务
    VERIFYING = "verifying"  # 测试 / 构建 / lint 命令或 /goal 评估
    DELEGATING = "delegating"  # subagent / swarm
    COMPACTING = "compacting"  # 压缩上下文
    WAITING = "waiting"  # 回合内短等待（sleep）
    AWAITING_APPROVAL = "awaiting_approval"  # 阻塞在审批（动画停，计时暂停）
    AWAITING_USER = "awaiting_user"  # 阻塞在等待回答（动画停，计时暂停）


_PHASE_LABELS = {
    StatusPhase.THINKING: "思考中",
    StatusPhase.RESPONDING: "生成中",
    StatusPhase.TOOL_RUNNING: "调用工具",
    StatusPhase.AWAITING_APPROVAL: "等待审批",
    StatusPhase.AWAITING_USER: "等待回答",
    StatusPhase.COMPACTING: "压缩上下文",
    StatusPhase.EVALUATING: "评估目标",
    StatusPhase.IDLE: "空闲",
}

_ACTIVITY_LABELS = {
    StatusActivity.IDLE: "空闲",
    StatusActivity.THINKING: "思考中",
    StatusActivity.RESPONDING: "生成中",
    StatusActivity.READING: "阅读中",
    StatusActivity.SEARCHING: "搜索中",
    StatusActivity.EDITING: "修改中",
    StatusActivity.EXECUTING: "执行中",
    StatusActivity.VERIFYING: "验证中",
    StatusActivity.DELEGATING: "委派中",
    StatusActivity.COMPACTING: "压缩上下文",
    StatusActivity.WAITING: "等待中",
    StatusActivity.AWAITING_APPROVAL: "等待审批",
    StatusActivity.AWAITING_USER: "等待回答",
}

# 活动 → 旧 StatusPhase 的默认映射（VERIFYING 在评估阶段会保留 EVALUATING）
_ACTIVITY_PHASES = {
    StatusActivity.IDLE: StatusPhase.IDLE,
    StatusActivity.THINKING: StatusPhase.THINKING,
    StatusActivity.RESPONDING: StatusPhase.RESPONDING,
    StatusActivity.READING: StatusPhase.TOOL_RUNNING,
    StatusActivity.SEARCHING: StatusPhase.TOOL_RUNNING,
    StatusActivity.EDITING: StatusPhase.TOOL_RUNNING,
    StatusActivity.EXECUTING: StatusPhase.TOOL_RUNNING,
    StatusActivity.VERIFYING: StatusPhase.TOOL_RUNNING,
    StatusActivity.DELEGATING: StatusPhase.TOOL_RUNNING,
    StatusActivity.COMPACTING: StatusPhase.COMPACTING,
    StatusActivity.WAITING: StatusPhase.TOOL_RUNNING,
    StatusActivity.AWAITING_APPROVAL: StatusPhase.AWAITING_APPROVAL,
    StatusActivity.AWAITING_USER: StatusPhase.AWAITING_USER,
}

# 旧 StatusPhase → 活动（用于没有显式设置活动时的动画与文案）
_PHASE_ACTIVITIES = {
    StatusPhase.IDLE: StatusActivity.IDLE,
    StatusPhase.THINKING: StatusActivity.THINKING,
    StatusPhase.RESPONDING: StatusActivity.RESPONDING,
    StatusPhase.TOOL_RUNNING: StatusActivity.EXECUTING,
    StatusPhase.AWAITING_APPROVAL: StatusActivity.AWAITING_APPROVAL,
    StatusPhase.AWAITING_USER: StatusActivity.AWAITING_USER,
    StatusPhase.COMPACTING: StatusActivity.COMPACTING,
    StatusPhase.EVALUATING: StatusActivity.VERIFYING,
}

# 只有这些活动会在标签后附加 detail
_ACTIVITY_DETAIL_ACTIVITIES = frozenset(
    {
        StatusActivity.THINKING,
        StatusActivity.READING,
        StatusActivity.SEARCHING,
        StatusActivity.EDITING,
        StatusActivity.EXECUTING,
        StatusActivity.VERIFYING,
        StatusActivity.DELEGATING,
        StatusActivity.WAITING,
        StatusActivity.AWAITING_APPROVAL,
        StatusActivity.AWAITING_USER,
    }
)

# 只有这些阶段会在标签后附加 detail（工具名），保持旧 phase_label 行为
_DETAIL_PHASES = frozenset(
    {
        StatusPhase.TOOL_RUNNING,
        StatusPhase.AWAITING_APPROVAL,
        StatusPhase.AWAITING_USER,
    }
)

# 会显示上下行 token 的阶段 / 活动
_MODEL_PHASES = frozenset({StatusPhase.THINKING, StatusPhase.RESPONDING})
_MODEL_ACTIVITIES = frozenset({StatusActivity.THINKING, StatusActivity.RESPONDING})


# ---- 动画 -----------------------------------------------------------------

# 各活动的 Unicode 字符帧（10 Hz 刷新；往复的已经展开成完整周期）
_THINKING_FRAMES = tuple("⠁⠃⠇⡇⣇⣧⣷⣿⣷⣧⣇⡇⠇⠃")
_READING_FRAMES = ("▰▱▱▱", "▱▰▱▱", "▱▱▰▱", "▱▱▱▰", "▱▱▰▱", "▱▰▱▱")
_EDITING_FRAMES = tuple("▁▂▃▄▅▆▇█▇▆▅▄▃▂")
_DELEGATING_FRAMES = ("⇢   ", " ⇢  ", "  ⇢ ", "   ⇢", "  ⇢ ", " ⇢  ")
_EXECUTING_FRAMES = ("▹··", "·▹·", "··▹")
_VERIFYING_FRAMES = tuple("◴◷◶◵")
_SEARCHING_FRAMES = tuple("◜◝◞◟")
_WAITING_FRAMES = ("·  ", "·· ", "···", " ··", "  ·", "   ")
_RESPONDING_FRAMES = tuple(SPINNER_UNICODE)
_ASCII_FRAMES = tuple(SPINNER_ASCII)

ACTIVITY_FRAMES_UNICODE: dict[StatusActivity, tuple[str, ...]] = {
    StatusActivity.IDLE: ("·",),
    StatusActivity.THINKING: _THINKING_FRAMES,
    StatusActivity.RESPONDING: _RESPONDING_FRAMES,
    StatusActivity.READING: _READING_FRAMES,
    StatusActivity.SEARCHING: _SEARCHING_FRAMES,
    StatusActivity.EDITING: _EDITING_FRAMES,
    StatusActivity.EXECUTING: _EXECUTING_FRAMES,
    StatusActivity.VERIFYING: _VERIFYING_FRAMES,
    StatusActivity.DELEGATING: _DELEGATING_FRAMES,
    StatusActivity.COMPACTING: _RESPONDING_FRAMES,
    StatusActivity.WAITING: _WAITING_FRAMES,
    StatusActivity.AWAITING_APPROVAL: ("⏸",),
    StatusActivity.AWAITING_USER: ("❓",),
}

# 无动画 / 减少动画时的静态符号
ACTIVITY_STATIC_UNICODE: dict[StatusActivity, str] = {
    StatusActivity.IDLE: "·",
    StatusActivity.THINKING: "◌",
    StatusActivity.RESPONDING: "●",
    StatusActivity.READING: "▱",
    StatusActivity.SEARCHING: "⌕",
    StatusActivity.EDITING: "✎",
    StatusActivity.EXECUTING: "▹",
    StatusActivity.VERIFYING: "◴",
    StatusActivity.DELEGATING: "⇢",
    StatusActivity.COMPACTING: "◌",
    StatusActivity.WAITING: "◷",
    StatusActivity.AWAITING_APPROVAL: "⏸",
    StatusActivity.AWAITING_USER: "❓",
}

# 验证结束时的定格符号
VERIFY_OK_GLYPH = "✓"
VERIFY_FAIL_GLYPH = "✗"


def activity_frames(activity: StatusActivity, *, unicode: bool = True) -> tuple[str, ...]:
    """返回活动的整周期字符帧；ASCII 回退统一使用 `|/-\\`。"""
    if not unicode:
        return _ASCII_FRAMES
    return ACTIVITY_FRAMES_UNICODE.get(activity, _ASCII_FRAMES)


def activity_static_glyph(activity: StatusActivity, *, unicode: bool = True) -> str:
    """无动画 / 减少动画 / 审批或等待回答暂停时的静态符号。"""
    if not unicode:
        return "-" if activity is StatusActivity.IDLE else "|"
    return ACTIVITY_STATIC_UNICODE.get(activity, "·")


def activity_glyph(
    activity: StatusActivity,
    frame: int = 0,
    *,
    unicode: bool = True,
    animate: bool = True,
) -> str:
    """按活动与帧号取当前帧字符；`animate=False` 或等待用户时返回静态符号。"""
    if not animate or activity in (
        StatusActivity.AWAITING_APPROVAL,
        StatusActivity.AWAITING_USER,
    ):
        return activity_static_glyph(activity, unicode=unicode)
    frames = activity_frames(activity, unicode=unicode)
    return frames[frame % len(frames)]


def spinner_glyph(frame: int, *, unicode: bool = True) -> str:
    """按帧号取 spinner 字符；不支持的终端用 ASCII 帧。"""
    frames = SPINNER_UNICODE if unicode else SPINNER_ASCII
    return frames[frame % len(frames)]


# ---- 文案与映射 -----------------------------------------------------------


def shorten_detail(text: str, *, limit: int = DETAIL_MAX_CHARS) -> str:
    """把活动详情（文件路径/关键词/命令开头）压成一行并截断。"""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 1:
        return collapsed[:limit]
    return collapsed[: limit - 1] + "…"


def _shorten_path(text: str, *, limit: int = DETAIL_MAX_CHARS) -> str:
    """路径类详情超长时保留结尾（文件名），前面用省略号。"""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 1:
        return collapsed[-limit:]
    return "…" + collapsed[-(limit - 1) :]


def phase_label(phase: StatusPhase, detail: str = "") -> str:
    """阶段标签：工具与等待阶段附带工具名，思考中附带思考过程的最新一行，其余只用固定文案。"""
    label = _PHASE_LABELS[phase]
    if phase in _DETAIL_PHASES and detail:
        return f"{label} {detail}"
    if phase is StatusPhase.THINKING and detail:  # 推理模型思考过程的最新一行
        return f"{label} · 💭 {detail}"
    return label


def activity_label(activity: StatusActivity, detail: str = "") -> str:
    """活动标签：按活动取中文文案；有 detail 时按活动规则附加。"""
    label = _ACTIVITY_LABELS[activity]
    if not detail or activity not in _ACTIVITY_DETAIL_ACTIVITIES:
        return label
    if activity is StatusActivity.THINKING:  # 推理模型思考过程的最新一行
        return f"{label} · 💭 {detail}"
    return f"{label} {detail}"


def phase_for_activity(
    activity: StatusActivity, *, current: StatusPhase | None = None
) -> StatusPhase:
    """活动对应的旧 `StatusPhase`；验证在评估阶段保留 `EVALUATING`。"""
    if activity is StatusActivity.VERIFYING and current is StatusPhase.EVALUATING:
        return StatusPhase.EVALUATING
    return _ACTIVITY_PHASES[activity]


def activity_for_phase(phase: StatusPhase) -> StatusActivity:
    """旧 `StatusPhase` 对应的默认活动。"""
    return _PHASE_ACTIVITIES[phase]


# 验证命令开头（去掉 sudo / 环境变量 / cd ... && 之后匹配）
_VERIFY_PREFIXES: tuple[tuple[str, ...], ...] = tuple(
    tuple(prefix.split())
    for prefix in (
        "pytest",
        "py.test",
        "python -m pytest",
        "python3 -m pytest",
        "uv run pytest",
        "uv run ruff",
        "uv run pyright",
        "make",
        "cmake --build",
        "ctest",
        "cargo test",
        "cargo build",
        "cargo check",
        "cargo clippy",
        "ruff",
        "pyright",
        "mypy",
        "flake8",
        "pylint",
        "npm test",
        "npm run test",
        "npm run build",
        "npm run lint",
        "pnpm test",
        "pnpm build",
        "yarn test",
        "yarn build",
        "tsc",
        "npx tsc",
        "go test",
        "go build",
        "go vet",
        "ninja",
        "meson test",
        "bazel test",
        "tox",
        "nox",
        "eslint",
        "prettier --check",
        "black --check",
    )
)

_CD_PREFIX = re.compile(r"^(?:\(?\s*cd\s+[^;&|]+(?:\s*&&\s*|\s*;\s*))")
_ENV_PREFIX = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")


def _strip_command_prefix(command: str) -> str:
    """去掉 `cd ... &&`、`sudo` 与 `KEY=值` 之类的前导部分，便于识别命令开头。"""
    text = " ".join(command.split())
    while True:
        changed = False
        if text.startswith("sudo "):
            text = text[5:].lstrip()
            changed = True
        # 前导环境变量赋值：FOO=bar cmd ...
        stripped = _strip_env_assignments(text)
        if stripped != text:
            text = stripped
            changed = True
        # cd dir && cmd / (cd dir; cmd)
        match = _CD_PREFIX.match(text)
        if match:
            text = text[match.end() :].lstrip()
            changed = True
        if not changed:
            return text


def _strip_env_assignments(text: str) -> str:
    match = _ENV_PREFIX.match(text)
    return text[match.end() :] if match else text


def _split_shell_segments(command: str) -> list[str]:
    """按顶层 shell 分隔符（`;`、`&&`、`||`、`|`、换行）拆分命令，跳过引号内内容。"""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2 if (i + 1 < n and command[i + 1] == "|") else 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


_UV_RUN_FLAGS_WITH_VAL = frozenset(
    {"--package", "-p", "--directory", "--project", "--python", "--with", "--extra", "--group"}
)


def _normalize_verify_tokens(segment: str) -> list[str]:
    """规范化单段命令 token：去掉前导包裹/路径与 ``uv run`` 选项，排除纯格式化写入。"""
    text = _strip_command_prefix(segment.lstrip("( ").rstrip(") "))
    if not text:
        return []
    tokens = text.split()
    while tokens and tokens[0] in ("time", "nice", "env", "exec", "command"):
        tokens = tokens[1:]
        if tokens and tokens[0].startswith("-") and tokens[0] != "--":
            while tokens and tokens[0].startswith("-"):
                tokens = tokens[1:]
    if not tokens:
        return []
    # 纯环境/激活前置段
    if tokens[0] in ("export", "source", ".", "cd", "unset", "set", "alias"):
        return []
    # 剥离可执行文件路径前缀（如 .venv/bin/python /path/to/pytest）
    exe = tokens[0].replace("\\", "/").rsplit("/", 1)[-1]
    tokens = [exe, *tokens[1:]]
    # uv run [--offline] [--no-sync] [--python 3.12] <cmd>
    if len(tokens) >= 3 and tokens[0] == "uv" and tokens[1] == "run":
        rest: list[str] = []
        idx = 2
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--":
                rest.extend(tokens[idx + 1 :])
                break
            if tok in _UV_RUN_FLAGS_WITH_VAL:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            rest.extend(tokens[idx:])
            break
        if rest:
            rest[0] = rest[0].replace("\\", "/").rsplit("/", 1)[-1]
            tokens = ["uv", "run", *rest]
    return tokens


def _is_format_only_write(tokens: list[str]) -> bool:
    """排除会改写文件且不带 ``--check`` 的纯格式化命令。"""
    if not tokens:
        return False
    base = tokens[2:] if len(tokens) >= 3 and tokens[0] == "uv" and tokens[1] == "run" else tokens
    if not base:
        return False
    if len(base) >= 2 and base[0] == "ruff" and base[1] == "format":
        return "--check" not in base and "--diff" not in base
    if base[0] in ("black", "prettier"):
        return "--check" not in base
    return False


def _match_verify_segment(segment: str) -> list[str] | None:
    tokens = _normalize_verify_tokens(segment)
    if not tokens or _is_format_only_write(tokens):
        return None
    for prefix in _VERIFY_PREFIXES:
        if len(tokens) < len(prefix):
            continue
        if tuple(tokens[: len(prefix)]) == prefix:
            return tokens
    return None


def is_verify_command(command: str) -> bool:
    """判断一条 shell 命令（含复合命令与管道）是否包含测试 / 构建 / lint 验证段。"""
    for segment in _split_shell_segments(command):
        if _match_verify_segment(segment) is not None:
            return True
    return False


def classify_verify_level(command: str) -> str:
    """返回验证命令等级：L1（静态/格式检查）、L2（构建/类型检查）、L3（单测）、L4（全量/集成）。"""
    best = 0
    for segment in _split_shell_segments(command):
        tokens = _match_verify_segment(segment)
        if tokens is None:
            continue
        joined = " ".join(tokens).lower()
        if any(
            k in joined
            for k in ("integration", "e2e", "all tests", "ctest", "bazel test", "tox", "nox")
        ):
            best = max(best, 4)
        elif any(
            k in joined
            for k in (
                "pytest",
                "py.test",
                "cargo test",
                "go test",
                "npm test",
                "pnpm test",
                "yarn test",
                "meson test",
            )
        ):
            best = max(best, 3)
        elif any(
            k in joined
            for k in (
                "pyright",
                "mypy",
                "tsc",
                "make",
                "cmake --build",
                "cargo build",
                "cargo check",
                "go build",
                "go vet",
                "ninja",
                "npm run build",
                "pnpm build",
                "yarn build",
            )
        ):
            best = max(best, 2)
        else:
            best = max(best, 1)
    return f"L{best}"


def _parse_arguments(arguments: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """把工具参数（JSON 字符串或映射）解析成 dict；解析失败返回空 dict。"""
    if arguments is None:
        return {}
    if isinstance(arguments, Mapping):
        return dict(arguments)
    if not isinstance(arguments, str) or not arguments.strip():
        return {}
    try:
        parsed = json.loads(arguments)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _arg_text(args: Mapping[str, Any], *keys: str) -> str:
    """按顺序取第一个非空字符串参数。"""
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _path_detail(raw: str, root: str | Path | None) -> str:
    """把工具参数里的路径转成相对工作区的展示文本并截断。"""
    if not raw:
        return ""
    path_text = raw.strip()
    if root is not None:
        try:
            path = Path(path_text)
            if path.is_absolute():
                path_text = os.path.relpath(path, Path(root))
            else:
                path_text = os.path.normpath(path_text)
        except (OSError, ValueError):
            pass
    path_text = path_text.replace("\\", "/")
    if path_text.startswith("./"):
        path_text = path_text[2:]
    return _shorten_path(path_text)


def _command_detail(command: str) -> str:
    """命令开头：只取第一行并截断。"""
    first = next((line.strip() for line in command.splitlines() if line.strip()), "")
    return shorten_detail(first)


# 工具 → 活动分类
_READ_TOOLS = frozenset({"read_file", "outline", "read_symbol", "result_read"})
_SEARCH_TOOLS = frozenset(
    {"grep", "glob", "list_dir", "web_search", "web_fetch", "find_symbol", "result_search"}
)
_EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "lsp_rename"})
_DELEGATE_TOOLS = frozenset({"subagent", "swarm"})


def activity_for_tool(
    name: str,
    arguments: str | Mapping[str, Any] | None = None,
    *,
    root: str | Path | None = None,
) -> tuple[StatusActivity, str]:
    """按工具名与参数推出 (活动, 详情)。

    - 阅读：`read_file`、`outline`、`read_symbol`、LSP 查询、`result_read` → 相对路径/ref
    - 搜索：`grep`、`glob`、`list_dir`、`web_search`、`web_fetch`、`find_symbol`、
      `result_search` → 关键词/网址
    - 修改：`write_file`、`edit_file`、`lsp_rename` → 相对路径
    - 执行：`run_command` 及后台任务 → 命令开头
    - 验证：`run_command` 且命令以测试/构建/lint 工具开头 → 命令开头
    - 委派：`subagent`、`swarm*` → 专家名 / 标签
    - 其余未知工具按“执行”归类，详情用工具名
    """
    tool = (name or "").strip()
    args = _parse_arguments(arguments)
    lowered = tool.lower()

    if lowered == "subagent":
        detail = _arg_text(args, "role", "description", "prompt")
        return StatusActivity.DELEGATING, shorten_detail(detail)
    if lowered == "swarm" or lowered.startswith("swarm_") or lowered == "swarm_spawn":
        detail = _arg_text(args, "role", "name", "worker", "description")
        if lowered == "swarm_spawn":
            detail = _arg_text(args, "name", "role", "description")
        return StatusActivity.DELEGATING, shorten_detail(detail)
    if lowered in _READ_TOOLS:
        raw_path = _arg_text(args, "path")
        if lowered == "result_read":
            detail = _arg_text(args, "ref") or _path_detail(raw_path, root)
        else:
            detail = _path_detail(raw_path, root)
        return StatusActivity.READING, detail
    if lowered.startswith("lsp_"):
        if lowered == "lsp_rename":
            return StatusActivity.EDITING, _path_detail(_arg_text(args, "path"), root)
        return StatusActivity.READING, _path_detail(_arg_text(args, "path"), root)
    if lowered in _SEARCH_TOOLS:
        if lowered == "grep" or lowered == "glob" or lowered == "result_search":
            detail = _arg_text(args, "pattern")
        elif lowered == "web_search":
            detail = _arg_text(args, "query")
        elif lowered == "web_fetch":
            detail = re.sub(r"^https?://", "", _arg_text(args, "url"), flags=re.IGNORECASE)
        elif lowered == "find_symbol":
            detail = _arg_text(args, "name")
        else:  # list_dir
            detail = _path_detail(_arg_text(args, "path"), root)
        return StatusActivity.SEARCHING, shorten_detail(detail)
    if lowered in _EDIT_TOOLS:
        detail = _path_detail(_arg_text(args, "path"), root)
        return StatusActivity.EDITING, detail
    if lowered == "todo_write":
        return StatusActivity.EDITING, "任务清单"
    if lowered == "sleep":
        raw_sec = args.get("seconds")
        sec_text = ""
        if (
            isinstance(raw_sec, int | float)
            and not isinstance(raw_sec, bool)
            and math.isfinite(raw_sec)
            and raw_sec > 0
        ):
            sec_text = f"{int(raw_sec)}s" if float(raw_sec).is_integer() else f"{raw_sec:g}s"
        reason = _arg_text(args, "reason")
        detail = f"{reason} · {sec_text}" if reason and sec_text else (reason or sec_text or "等待")
        return StatusActivity.WAITING, shorten_detail(detail)
    if lowered == "schedule":
        action = _arg_text(args, "action").lower()
        return (
            StatusActivity.READING if action == "list" else StatusActivity.EDITING,
            "定时任务",
        )
    if lowered == "ssh_exec":
        host = _arg_text(args, "host")
        command = _command_detail(_arg_text(args, "command"))
        detail = f"{host}: {command}" if host and command else (host or command)
        return StatusActivity.EXECUTING, shorten_detail(detail)
    if lowered in ("run_command", "command_output", "command_kill") or lowered.startswith(
        "background"
    ):
        if lowered == "run_command":
            command = _arg_text(args, "command")
            detail = _command_detail(command)
            if is_verify_command(command):
                return StatusActivity.VERIFYING, detail
            return StatusActivity.EXECUTING, detail
        detail = _arg_text(args, "job_id", "command")
        return StatusActivity.EXECUTING, shorten_detail(detail)
    if lowered == "calculate":
        return StatusActivity.EXECUTING, shorten_detail(_arg_text(args, "expression"))
    return StatusActivity.EXECUTING, shorten_detail(tool)


# ---- 耗时与 token 文本 -----------------------------------------------------


def format_tokens(count: int) -> str:
    """把 token 数格式化成紧凑短文本：356 -> 356，8200 -> 8.2k。"""
    if count < 1000:
        return str(max(0, count))
    scaled = float(count)
    units = ("k", "m", "b", "t")
    for index, unit in enumerate(units):
        scaled /= 1000.0
        rounded = round(scaled, 1)
        if rounded < 1000.0 or index == len(units) - 1:
            text = f"{rounded:.1f}".rstrip("0").rstrip(".")
            return f"{text}{unit}"
    return str(count)


def format_elapsed(seconds: float, *, precise: bool = False) -> str:
    """把秒数格式化为耗时文本。

    - 运行中 `precise=False`：`3s`（整数秒，避免每秒刷新抖动）；
    - 结束汇总 `precise=True`：`<60s` 保留一位小数（`4.2s`）；`>=60s` 统一 `1m05s`，
      `>=1h` 统一 `1h02m`。
    """
    if not math.isfinite(seconds) or seconds < 0:
        seconds = 0.0
    if precise and seconds < 59.95:
        return f"{seconds:.1f}s"
    total = round(seconds) if precise else int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins:02d}m"


def format_rate(tok_per_s: float) -> str:
    """把生成速率格式化成紧凑短文本，例如 ``42.5 tok/s`` 或 ``128 tok/s``。"""
    if tok_per_s <= 0:
        return "0 tok/s"
    if tok_per_s >= 100:
        return f"{tok_per_s:.0f} tok/s"
    return f"{tok_per_s:.1f} tok/s"


# ---- 快照 -----------------------------------------------------------------


@dataclass(frozen=True)
class StatusSnapshot:
    """某一时刻的状态快照；冻结对象可在渲染线程安全读取。"""

    phase: StatusPhase = StatusPhase.IDLE
    detail: str = ""
    turn_elapsed: float = 0.0  # 本轮主动耗时（排除审批与等待回答）
    phase_elapsed: float = 0.0  # 当前阶段耗时（排除审批与等待回答）
    active: bool = False  # 是否处于一个正在运行的回合
    # ---- 0009 §10 新增 ----
    activity: StatusActivity = StatusActivity.IDLE  # 细分活动；IDLE 表示走旧 phase 文案
    activity_detail: str = ""  # 活动详情（路径/关键词/命令开头/思考摘要）
    step_elapsed: float = 0.0  # 当前一步（一次模型调用或一次工具调用）的主动耗时
    tokens_up: int = 0  # 本次模型请求的输入 token（估算或真实）
    tokens_down: int = 0  # 本次模型请求已收到的输出 token（估算或真实）
    tokens_estimated: bool = False  # 上面的 token 是否还是估算值
    paused: bool = False  # 是否因等待审批或等待回答而暂停（动画停、计时冻结）
    live_output_tokens: int = 0  # 本步流式接收中的估算输出 token
    live_tok_per_s: float = 0.0  # 本步流式生成中的估算速率（tok/s）


def status_label(snapshot: StatusSnapshot) -> str:
    """快照对应的活动/阶段文案（含 detail）。"""
    if snapshot.activity is not StatusActivity.IDLE:
        return activity_label(snapshot.activity, snapshot.activity_detail)
    return phase_label(snapshot.phase, snapshot.detail)


def status_glyph(
    snapshot: StatusSnapshot,
    frame: int = 0,
    *,
    unicode: bool = True,
    animate: bool = True,
) -> str:
    """快照对应的当前帧字符；等待审批、等待回答或 `animate=False` 时返回静态符号。"""
    active_animate = animate and not snapshot.paused
    if snapshot.activity is not StatusActivity.IDLE:
        return activity_glyph(snapshot.activity, frame, unicode=unicode, animate=active_animate)
    if snapshot.paused or snapshot.phase in (
        StatusPhase.AWAITING_APPROVAL,
        StatusPhase.AWAITING_USER,
    ):
        waiting = (
            StatusActivity.AWAITING_USER
            if snapshot.phase is StatusPhase.AWAITING_USER
            else StatusActivity.AWAITING_APPROVAL
        )
        return activity_glyph(waiting, frame, unicode=unicode, animate=False)
    if not animate:
        activity = activity_for_phase(snapshot.phase)
        return activity_glyph(activity, frame, unicode=unicode, animate=False)
    return spinner_glyph(frame, unicode=unicode)


def snapshot_shows_tokens(snapshot: StatusSnapshot) -> bool:
    """当前快照是否属于模型阶段（只有模型阶段显示上下行 token）。"""
    if snapshot.activity is not StatusActivity.IDLE:
        return snapshot.activity in _MODEL_ACTIVITIES
    return snapshot.phase in _MODEL_PHASES


def format_status_line(
    snapshot: StatusSnapshot,
    *,
    frame: int = 0,
    unicode: bool = True,
    width: int | None = None,
    animate: bool = True,
    show_hint: bool = True,
) -> str:
    """把一个状态快照格式化成单行忙碌行纯文本（不含颜色与光标控制）。

    模型阶段示例（`show_hint=False`）：
    `⠋ 思考中 12s · ↑ 8.2k ↓ 356 · 本轮 1m05s`

    工具阶段只显示本步耗时，不显示 token：
    `▱ 阅读中 foo.py 3s · 本轮 1m05s`
    """
    if not snapshot.active or snapshot.phase is StatusPhase.IDLE:
        return ""
    glyph = status_glyph(snapshot, frame, unicode=unicode, animate=animate)
    label = status_label(snapshot)
    parts = [f"{glyph} {label} {format_elapsed(snapshot.step_elapsed)}"]
    if snapshot_shows_tokens(snapshot):
        if snapshot.tokens_up > 0 or snapshot.tokens_down > 0:
            parts.append(
                f"↑ {format_tokens(snapshot.tokens_up)} ↓ {format_tokens(snapshot.tokens_down)}"
            )
        if snapshot.live_tok_per_s > 0:
            parts.append(format_rate(snapshot.live_tok_per_s))
    parts.append(f"本轮 {format_elapsed(snapshot.turn_elapsed)}")
    if show_hint:
        parts.append("Ctrl-C 取消")
    text = " · ".join(parts)
    if width is not None:
        if width <= 0:
            return ""
        if len(text) > width:
            text = text[: max(0, width - 1)] + "…"
    return text


# ---- 状态机 ---------------------------------------------------------------


class StatusTracker:
    """状态迁移与计时；写入在主事件循环，读取可来自渲染线程。

    耗时用单调时钟现算，不靠业务代码累加秒数；审批等待或等待回答期间调用方进入
    `AWAITING_APPROVAL` / `AWAITING_USER`，时钟暂停，离开该阶段后继续，等待不计入耗时。

    活动与 token：
    - `enter(phase, detail)` 保持旧的粗粒度阶段语义，并把活动清回 IDLE；
    - `enter_activity(activity, detail)` 设置细分活动，并映射到对应阶段；
    - `reset_step(tokens_up, estimated=...)` 在发起模型请求前重置本步的计时、
      上行估算与已收下行估算；
    - `update_tokens_down(...)` 在流式期间更新估算下行；
    - `set_step_usage(up, down)` 在真实用量返回后替换成真实值。
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._phase = StatusPhase.IDLE
        self._detail = ""
        self._active = False
        self._turn_started = 0.0
        self._phase_started = 0.0  # 阶段开始时已经走过的主动耗时
        self._paused_at: float | None = None  # 进入审批/等待回答时的墙钟时间
        self._paused_total = 0.0  # 累计被暂停的墙钟时间
        self._final_elapsed = 0.0  # 结束后保留的最终主动耗时
        # ---- 0009 §10 新增 ----
        self._activity = StatusActivity.IDLE
        self._activity_detail = ""
        self._step_started = 0.0  # 当前一步开始时已经走过的主动耗时
        self._tokens_up = 0
        self._tokens_down = 0
        self._tokens_estimated = False
        self._stream_started: float | None = None  # 当前模型步首个输出片段到达时的主动耗时
        self._stream_tokens = 0  # 当前模型步估算已收到的输出 token 数

    @property
    def active(self) -> bool:
        """当前是否处于运行中的回合。"""
        return self._active

    def begin_turn(self) -> None:
        """开始一轮用户任务：重置计时并进入“思考中”。"""
        now = self._now()
        self._active = True
        self._phase = StatusPhase.THINKING
        self._detail = ""
        self._turn_started = now
        self._phase_started = 0.0
        self._paused_at = None
        self._paused_total = 0.0
        self._final_elapsed = 0.0
        self._activity = StatusActivity.IDLE
        self._activity_detail = ""
        self._step_started = 0.0
        self._tokens_up = 0
        self._tokens_down = 0
        self._tokens_estimated = False
        self._stream_started = None
        self._stream_tokens = 0

    def enter(self, phase: StatusPhase, detail: str = "") -> None:
        """切换到指定阶段（兼容旧接口）；回合未开始或已结束时忽略。"""
        if not self._active or phase is StatusPhase.IDLE:
            return
        self._apply_phase(phase, detail, activity=None)

    def enter_activity(self, activity: StatusActivity, detail: str = "") -> None:
        """切换到指定活动；自动映射到旧阶段，回合未开始或已结束时忽略。"""
        if not self._active or activity is StatusActivity.IDLE:
            return
        phase = phase_for_activity(activity, current=self._phase)
        self._apply_phase(phase, detail, activity=(activity, detail))

    def _apply_phase(
        self,
        phase: StatusPhase,
        detail: str,
        *,
        activity: tuple[StatusActivity, str] | None,
    ) -> None:
        """阶段/活动迁移的唯一入口；保持旧 enter 的计时规则。"""
        now = self._now()

        if phase in (StatusPhase.AWAITING_APPROVAL, StatusPhase.AWAITING_USER):
            if self._phase is not phase:
                self._phase = phase
                self._detail = detail
                self._phase_started = self._active_elapsed(now)
            else:
                self._detail = detail
            if activity is None:
                self._activity = StatusActivity.IDLE
                self._activity_detail = ""
            else:
                self._activity, self._activity_detail = activity
            if self._paused_at is None:
                self._paused_at = now
            return

        # 任何非等待阶段都表示离开审批/等待回答，继续计时
        if self._paused_at is not None:
            self._paused_total += max(0.0, now - self._paused_at)
            self._paused_at = None

        old_phase = self._phase
        old_activity = self._activity
        old_activity_detail = self._activity_detail
        phase_changed = phase is not old_phase
        detail_changed = detail != self._detail
        if activity is None:
            activity_changed = old_activity is not StatusActivity.IDLE
        else:
            activity_changed = activity[0] is not old_activity or (
                activity[1] != old_activity_detail
            )

        if not phase_changed and not detail_changed and not activity_changed:
            return

        elapsed = self._active_elapsed(now)
        # 重置阶段计时的条件：换阶段；或工具阶段换工具/换活动（旧规则：换工具重置）
        reset_phase = phase_changed or (
            phase is StatusPhase.TOOL_RUNNING and (detail_changed or activity_changed)
        )
        if reset_phase:
            self._phase_started = elapsed
            # 模型调用内部从思考切到生成不清零本步计时，其余步骤切换清零
            both_model = old_phase in _MODEL_PHASES and phase in _MODEL_PHASES
            if not both_model:
                self._step_started = elapsed

        self._phase = phase
        self._detail = detail
        if activity is None:
            self._activity = StatusActivity.IDLE
            self._activity_detail = ""
        else:
            self._activity, self._activity_detail = activity
        if phase not in _MODEL_PHASES:
            self._stream_started = None
            self._stream_tokens = 0

    def finish(self) -> float:
        """结束当前回合，冻结最终主动耗时并回到空闲；返回最终耗时。"""
        if self._active:
            self._final_elapsed = self._active_elapsed(self._now())
        self._active = False
        self._phase = StatusPhase.IDLE
        self._detail = ""
        self._phase_started = 0.0
        self._paused_at = None
        self._paused_total = 0.0
        self._activity = StatusActivity.IDLE
        self._activity_detail = ""
        self._step_started = 0.0
        self._tokens_up = 0
        self._tokens_down = 0
        self._tokens_estimated = False
        self._stream_started = None
        self._stream_tokens = 0
        return self._final_elapsed

    # ---- 本步 token -------------------------------------------------------

    def reset_step(self, tokens_up: int = 0, *, estimated: bool = True) -> None:
        """开始新的模型调用：重置本步计时与 token，写入估算上行。"""
        if not self._active:
            return
        self._step_started = self._active_elapsed(self._now())
        self._tokens_up = max(0, tokens_up)
        self._tokens_down = 0
        self._tokens_estimated = estimated
        self._stream_started = None
        self._stream_tokens = 0

    def set_tokens_up(self, tokens_up: int, *, estimated: bool = False) -> None:
        """更新本步上行 token（估算或真实）。"""
        if not self._active:
            return
        self._tokens_up = max(0, tokens_up)
        self._tokens_estimated = estimated

    def update_tokens_down(self, tokens_down: int, *, estimated: bool = True) -> None:
        """流式期间更新本步已收到的下行 token 估算，并同步实时 tok/s 窗口。"""
        if not self._active:
            return
        self._tokens_down = max(0, tokens_down)
        self._tokens_estimated = estimated
        self.record_stream_tokens(tokens_down)

    def set_step_usage(self, prompt_tokens: int, completion_tokens: int) -> None:
        """真实用量返回后，用真实上下行替换本步估算值。"""
        if not self._active:
            return
        self._tokens_up = max(0, prompt_tokens)
        self._tokens_down = max(0, completion_tokens)
        self._tokens_estimated = False

    def reset_stream(self) -> None:
        """新一轮模型请求发出前清空流式输出速率窗口。"""
        self._stream_started = None
        self._stream_tokens = 0

    def record_stream_tokens(self, tokens_down: int) -> None:
        """记录当前模型请求已收到的估算输出 token，用来实时计算 tok/s。"""
        if not self._active:
            return
        value = max(0, tokens_down)
        if value == 0:
            self._stream_started = None
            self._stream_tokens = 0
            return
        if self._stream_started is None:
            self._stream_started = self._active_elapsed(self._now())
        self._stream_tokens = value

    def snapshot(self, now: float | None = None) -> StatusSnapshot:
        """取当前状态快照；`now` 可传入渲染帧时间避免重复取钟。"""
        if not self._active:
            return StatusSnapshot(
                phase=StatusPhase.IDLE,
                detail="",
                turn_elapsed=self._final_elapsed,
                phase_elapsed=0.0,
                active=False,
            )
        current = self._now() if now is None else now
        elapsed = self._active_elapsed(current)
        paused = self._paused_at is not None or self._phase in (
            StatusPhase.AWAITING_APPROVAL,
            StatusPhase.AWAITING_USER,
        )
        live_rate = 0.0
        if self._stream_started is not None and self._stream_tokens >= 3:
            stream_elapsed = elapsed - self._stream_started
            if stream_elapsed >= 0.2:
                live_rate = self._stream_tokens / stream_elapsed
        return StatusSnapshot(
            phase=self._phase,
            detail=self._detail,
            turn_elapsed=elapsed,
            phase_elapsed=max(0.0, elapsed - self._phase_started),
            active=True,
            activity=self._activity,
            activity_detail=self._activity_detail,
            step_elapsed=max(0.0, elapsed - self._step_started),
            tokens_up=self._tokens_up,
            tokens_down=self._tokens_down,
            tokens_estimated=self._tokens_estimated,
            paused=paused,
            live_output_tokens=self._stream_tokens,
            live_tok_per_s=live_rate,
        )

    def _active_elapsed(self, now: float) -> float:
        """主动耗时 = 墙钟 - 累计暂停 - 当前正在暂停的时间。"""
        if not self._active:
            return self._final_elapsed
        elapsed = now - self._turn_started - self._paused_total
        if self._paused_at is not None:
            elapsed -= max(0.0, now - self._paused_at)
        return max(0.0, elapsed)
