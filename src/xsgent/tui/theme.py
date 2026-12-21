"""TUI 主题与视觉辅助：配色方案、权限徽标样式与路径缩写。

参考 Claude Code 的暖炭黑 + 赤陶橙主色与 Hermes TUI（WSL）的暖金状态点缀，
提供深色（默认）与浅色两套高对比 Textual 主题，避免默认蓝底边框的生硬感。
"""

from __future__ import annotations

from pathlib import Path

from textual.theme import Theme

from xsgent.agent.goal import GoalStatus
from xsgent.agent.permissions import PermissionState, SandboxMode

XSGENT_DARK_THEME = Theme(
    name="xsgent-dark",
    primary="#d97757",
    secondary="#6cb6ff",
    accent="#e5a93c",
    foreground="#e6edf3",
    background="#000000",
    surface="#121314",
    panel="#2a3a4d",
    boost="#1c1f24",
    success="#3fb950",
    warning="#d29922",
    error="#f85149",
    dark=True,
)

XSGENT_LIGHT_THEME = Theme(
    name="xsgent-light",
    primary="#c45a38",
    secondary="#0969da",
    accent="#b45309",
    foreground="#1f2328",
    background="#faf8f5",
    surface="#f2efe9",
    panel="#e7e2d8",
    boost="#ddd6c9",
    success="#1a7f37",
    warning="#9a6700",
    error="#cf222e",
    dark=False,
)


def permission_badge(state: PermissionState) -> tuple[str, str]:
    """按当前权限状态返回 (状态图标, Rich 颜色样式)。"""
    preset = state.preset_name
    if preset == "read-only" or state.sandbox is SandboxMode.READ_ONLY:
        return "◈", "bold #6cb6ff"
    if preset == "danger-full-access" or state.sandbox is SandboxMode.DANGER_FULL_ACCESS:
        return "⚠", "bold #f85149"
    if preset == "workspace-write":
        return "●", "bold #3fb950"
    return "◆", "bold #d29922"


def goal_badge(status: GoalStatus) -> tuple[str, str]:
    """按 /goal 状态返回 (图标, Rich 颜色样式)。"""
    if status is GoalStatus.ACTIVE:
        return "⊙", "bold #e5a93c"
    if status is GoalStatus.PAUSED:
        return "⏸", "bold #d29922"
    if status is GoalStatus.COMPLETE:
        return "✓", "bold #3fb950"
    return "!", "bold #f85149"


def shorten_path(path: Path, *, max_chars: int = 44) -> str:
    """把工作目录格式化为紧凑可读路径（优先折叠 $HOME 为 ~）。"""
    try:
        home = Path.home().resolve()
        resolved = path.resolve()
        if resolved == home:
            text = "~"
        elif resolved.is_relative_to(home):
            text = f"~/{resolved.relative_to(home).as_posix()}"
        else:
            text = str(path)
    except OSError:
        text = str(path)

    if len(text) <= max_chars or max_chars < 8:
        return text
    tail = text[-(max_chars - 2) :]
    slash = tail.find("/")
    if slash > 0 and len(tail) - slash >= 6:
        return f"…{tail[slash:]}"
    return f"…{tail}"
