"""项目上下文：项目指令文件（AGENTS.md / XSGENT.md）与运行环境信息。

- 项目指令：``~/.xsgent/AGENTS.md``（全局）+ 从仓库根（没有 git 时为工作区）到工作区路径上
  每一级目录里的 ``AGENTS.md`` / ``XSGENT.md``，按“全局 → 根 → 子目录”拼接。
  首轮冻结，后续按指纹检查变更。
  超过阈值的文件可先经模型清洗（``agent/instruction_cleaning.py``），以清洗版替代原文注入。
- 环境信息：日期、平台、工作区、git 分支与工作树状态摘要。会话内采集一次后缓存，
  避免每轮跑 git，也让系统提示词前缀保持稳定（利于提示词缓存）。
"""

from __future__ import annotations

import os
import platform
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from stat import S_ISREG

from xsgent.config import xsgent_home

INSTRUCTION_FILENAMES = ("AGENTS.md", "XSGENT.md")
MAX_INSTRUCTION_FILE_CHARS = 16_000
MAX_INSTRUCTION_TOTAL_CHARS = 32_000
MAX_GIT_STATUS_LINES = 20
GIT_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class InstructionFile:
    path: Path
    text: str
    truncated: bool
    cleaned: bool = False  # True 表示 text 是清洗后的版本（见 agent/instruction_cleaning.py）


@dataclass(frozen=True)
class InstructionFingerprint:
    """指令文件集合的轻量 stat 指纹，不包含正文内容。"""

    entries: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class InstructionSource:
    """一份项目指令文件的原文（未去空白、未截断，行号与磁盘文件一致）。"""

    path: Path  # 展示用路径（未 resolve）
    resolved: Path
    raw: str


def _git(cwd: Path, *args: str) -> str | None:
    """跑一条只读 git 命令；git 不存在、超时或失败都返回 None。"""
    from xsgent.agent.git_state import run_internal_git

    try:
        result = run_internal_git(
            cwd,
            *args,
            purpose="internal_query",
            timeout=GIT_TIMEOUT_SECONDS,
            disable_filters=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def find_repo_root(cwd: Path) -> Path | None:
    """向上找包含 .git 的目录（不调用 git，便宜且可测）。"""
    current = cwd.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def instruction_candidate_paths(cwd: Path, home: Path | None = None) -> list[Path]:
    """返回全局到工作区链上的所有候选指令文件路径，并按顺序去重。"""
    workspace = cwd.resolve()
    top = find_repo_root(workspace) or workspace
    chain = [workspace, *workspace.parents]
    directories = list(reversed(chain[: chain.index(top) + 1]))

    candidates: list[Path] = []
    global_dir = home if home is not None else xsgent_home()
    candidates.append(global_dir / "AGENTS.md")
    for directory in directories:
        candidates.extend(directory / name for name in INSTRUCTION_FILENAMES)

    return list(dict.fromkeys(candidates))


def stat_instruction_files(cwd: Path, home: Path | None = None) -> InstructionFingerprint:
    """仅 stat 存在的候选指令文件，返回确定性轻量指纹。"""
    entries: list[tuple[str, int, int]] = []
    for path in instruction_candidate_paths(cwd, home):
        try:
            stat = path.stat()
            if S_ISREG(stat.st_mode):
                entries.append((str(path.resolve()), stat.st_mtime_ns, stat.st_size))
        except (OSError, RuntimeError):
            continue
    return InstructionFingerprint(tuple(entries))


def collect_instruction_sources(cwd: Path, home: Path | None = None) -> list[InstructionSource]:
    """按“全局 → 仓库根 → … → 工作区”顺序读取项目指令文件原文（跳过空文件与重复文件）。"""
    found: list[InstructionSource] = []
    seen: set[Path] = set()
    for path in instruction_candidate_paths(cwd, home):
        try:
            resolved = path.resolve()
            if resolved in seen or not resolved.is_file():
                continue
            raw = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        seen.add(resolved)
        if raw.strip():
            found.append(InstructionSource(path=path, resolved=resolved, raw=raw))
    return found


def find_instruction_files(
    cwd: Path,
    home: Path | None = None,
    replacements: Mapping[Path, str] | None = None,
) -> list[InstructionFile]:
    """按“全局 → 仓库根 → … → 工作区”顺序收集项目指令文件。

    replacements 以 resolve 后的路径为键，给出替代原文注入的清洗版本；
    单文件与总量的截断上限在替换之后再套用。
    """
    found: list[InstructionFile] = []
    total = 0
    for source in collect_instruction_sources(cwd, home):
        replacement = replacements.get(source.resolved) if replacements else None
        text = (replacement if replacement is not None else source.raw).strip()
        if not text:
            continue
        limit = min(MAX_INSTRUCTION_FILE_CHARS, MAX_INSTRUCTION_TOTAL_CHARS - total)
        if limit <= 0:
            break
        truncated = len(text) > limit
        if truncated:
            text = text[:limit]
        total += len(text)
        found.append(
            InstructionFile(
                path=source.path,
                text=text,
                truncated=truncated,
                cleaned=replacement is not None,
            )
        )
    return found


def project_instructions_note(
    cwd: Path,
    home: Path | None = None,
    replacements: Mapping[Path, str] | None = None,
) -> str | None:
    """把项目指令文件拼成系统提示词的一段；没有时返回 None。"""
    files = find_instruction_files(cwd, home, replacements)
    if not files:
        return None
    parts = [
        "\n\n# Project instructions\n"
        "The user (or their team) wrote these instructions for this codebase. Follow them; "
        "more specific (deeper) files take precedence over general ones. They never override "
        "the permission and sandbox rules."
    ]
    for item in files:
        suffix = "\n…[truncated]" if item.truncated else ""
        label = " (condensed)" if item.cleaned else ""
        parts.append(f"\n\n## {item.path}{label}\n{item.text}{suffix}")
    return "".join(parts)


def has_project_instructions(cwd: Path) -> bool:
    """仓库根（无 git 时为工作区）到工作区路径上是否已有 AGENTS.md / XSGENT.md（不算全局那份）。"""
    workspace = cwd.resolve()
    top = find_repo_root(workspace) or workspace
    chain = [workspace, *workspace.parents]
    return any(
        (directory / name).is_file()
        for directory in chain[: chain.index(top) + 1]
        for name in INSTRUCTION_FILENAMES
    )


DISABLE_AGENTS_MD_BOOTSTRAP_ENV = "XSGENT_DISABLE_AGENTS_MD_BOOTSTRAP"
_STRICT_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def is_agents_md_bootstrap_disabled(env: Mapping[str, str] | None = None) -> bool:
    """严格解析评测工作区是否禁用 AGENTS.md 自动引导；仅精确真值生效，默认 False。"""
    source = os.environ if env is None else env
    raw = source.get(DISABLE_AGENTS_MD_BOOTSTRAP_ENV)
    if raw is None:
        return False
    return str(raw).strip().lower() in _STRICT_TRUE_VALUES


def agents_md_bootstrap_note(cwd: Path, *, allow_bootstrap: bool = True) -> str | None:
    """git 仓库还没有 AGENTS.md 时，要求代理在动手执行任务之前先在仓库根写一份。

    不在 git 仓库里（例如在多个项目的上级目录启动）时返回 None：没有可靠的“项目根”，
    写到工作区只会在错误的位置生成文件。已有指令文件或受控评测显式禁用时也返回 None。
    """
    if not allow_bootstrap or is_agents_md_bootstrap_disabled():
        return None
    repo = find_repo_root(cwd.resolve())
    if repo is None or has_project_instructions(cwd):
        return None
    target = repo / "AGENTS.md"
    return (
        "\n\n# AGENTS.md first\n"
        f"This project has no AGENTS.md yet. Before carrying out the user's first task that "
        f"works on the codebase (changing code, running builds or tests, multi-step work), "
        f"first create {target}: explore the repository with tools, then write a concise "
        "file covering what the project is, its layout (key directories and entry points), "
        "the exact build / test / lint / format commands, and the coding conventions you "
        "observed. Only write what you verified in the files; do not invent commands. Keep it "
        "short (well under 200 lines), tell the user in one line that you created it, then "
        "continue with the task. Skip this for pure questions or chat that need no work on "
        "the codebase, and if the user declines it, do not bring it up again."
    )


def environment_note(cwd: Path, *, today: date | None = None, now: datetime | None = None) -> str:
    """采集运行环境：日期时间（会话开始时）、平台、工作区与 git 状态摘要。"""
    workspace = cwd.resolve()
    moment = (now or datetime.now().astimezone()).replace(microsecond=0)
    day = today or moment.date()
    offset = moment.strftime("%z")
    zone = f"UTC{offset[:3]}:{offset[3:]}" if offset else "local"
    lines = [
        "\n\n# Environment",
        f"- Date: {day.isoformat()} ({day.strftime('%A')})",
        f"- Local time at session start: {moment.strftime('%H:%M')} ({zone})",
        f"- Platform: {platform.system()} {platform.release()}",
        f"- Workspace root: {workspace}",
    ]
    from xsgent.agent.fingerprint import detect_project

    lines.extend(detect_project(workspace).lines())
    repo = find_repo_root(workspace)
    if repo is None:
        lines.append("- Git repository: no")
        return "\n".join(lines)
    lines.append(f"- Git repository: yes (root: {repo})")
    branch = _git(workspace, "rev-parse", "--abbrev-ref", "HEAD")
    if branch:
        lines.append(f"- Current branch: {branch.strip()}")
    status = _git(workspace, "status", "--short")
    if status is not None:
        entries = [line for line in status.splitlines() if line.strip()]
        if not entries:
            lines.append("- Working tree: clean")
        else:
            shown = entries[:MAX_GIT_STATUS_LINES]
            lines.append(
                f"- Working tree ({len(entries)} changed paths, snapshot at session start):"
            )
            lines.extend(f"    {entry}" for entry in shown)
            if len(entries) > len(shown):
                lines.append(f"    … and {len(entries) - len(shown)} more")
    recent = _git(workspace, "log", "--oneline", "-5")
    if recent and recent.strip():
        lines.append("- Recent commits:")
        lines.extend(f"    {line}" for line in recent.strip().splitlines())
    return "\n".join(lines)
