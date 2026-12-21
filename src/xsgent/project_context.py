"""项目上下文：项目指令文件（AGENTS.md / XSGENT.md）与运行环境信息。

- 项目指令：``~/.xsgent/AGENTS.md``（全局）+ 从仓库根（没有 git 时为工作区）到工作区路径上
  每一级目录里的 ``AGENTS.md`` / ``XSGENT.md``，按“全局 → 根 → 子目录”拼接。每轮重读，改完即生效。
- 环境信息：日期、平台、工作区、git 分支与工作树状态摘要。会话内采集一次后缓存，
  避免每轮跑 git，也让系统提示词前缀保持稳定（利于提示词缓存）。
"""

from __future__ import annotations

import platform
import subprocess
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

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


def _git(cwd: Path, *args: str) -> str | None:
    """跑一条只读 git 命令；git 不存在、超时或失败都返回 None。"""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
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


def find_instruction_files(cwd: Path, home: Path | None = None) -> list[InstructionFile]:
    """按“全局 → 仓库根 → … → 工作区”顺序收集项目指令文件。"""
    workspace = cwd.resolve()
    top = find_repo_root(workspace) or workspace
    chain = [workspace, *workspace.parents]
    directories = list(reversed(chain[: chain.index(top) + 1]))

    candidates: list[Path] = []
    global_dir = home if home is not None else xsgent_home()
    candidates.append(global_dir / "AGENTS.md")
    for directory in directories:
        candidates.extend(directory / name for name in INSTRUCTION_FILENAMES)

    found: list[InstructionFile] = []
    seen: set[Path] = set()
    total = 0
    for path in candidates:
        try:
            resolved = path.resolve()
            if resolved in seen or not resolved.is_file():
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        seen.add(resolved)
        if not text:
            continue
        limit = min(MAX_INSTRUCTION_FILE_CHARS, MAX_INSTRUCTION_TOTAL_CHARS - total)
        if limit <= 0:
            break
        truncated = len(text) > limit
        if truncated:
            text = text[:limit]
        total += len(text)
        found.append(InstructionFile(path=path, text=text, truncated=truncated))
    return found


def project_instructions_note(cwd: Path, home: Path | None = None) -> str | None:
    """把项目指令文件拼成系统提示词的一段；没有时返回 None。"""
    files = find_instruction_files(cwd, home)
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
        parts.append(f"\n\n## {item.path}\n{item.text}{suffix}")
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


def agents_md_bootstrap_note(cwd: Path) -> str | None:
    """项目还没有 AGENTS.md 时，要求代理在动手执行任务之前先写一份；已有则返回 None。"""
    if has_project_instructions(cwd):
        return None
    target = (find_repo_root(cwd.resolve()) or cwd.resolve()) / "AGENTS.md"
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
