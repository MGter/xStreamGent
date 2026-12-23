"""TUI 主题与视觉辅助：配色方案、权限徽标样式与路径缩写。

参考 Claude Code 的暖炭黑 + 赤陶橙主色与 Hermes TUI（WSL）的暖金状态点缀，
提供深色（默认）与浅色两套高对比 Textual 主题，以及一批参照 btop 的可选配色。
"""

from __future__ import annotations

from pathlib import Path

from rich.color import Color as RichColor
from rich.color_triplet import ColorTriplet
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.color import Color
from textual.filter import LineFilter
from textual.theme import Theme

from xsgent.agent.goal import GoalStatus
from xsgent.agent.permissions import PermissionState, SandboxMode

XSGENT_DARK_THEME = Theme(
    name="xsgent-dark",
    primary="#66a3ff",
    secondary="#7ab3ff",
    accent="#e0b05c",
    foreground="#eceef2",
    background="#000000",
    surface="#161618",
    panel="#2c3a4f",
    boost="#222428",
    success="#72c48c",
    warning="#deb04f",
    error="#f08078",
    dark=True,
)

XSGENT_LIGHT_THEME = Theme(
    name="xsgent-light",
    primary="#2563eb",
    secondary="#1d5fd1",
    accent="#8f5c00",
    foreground="#181c24",
    background="#fafbfc",
    surface="#f2f4f7",
    panel="#cfd5e0",
    boost="#e7eaf0",
    success="#1e7a3d",
    warning="#8a5d00",
    error="#b93329",
    dark=False,
)


# 每个面板一种边框色（参照 btop 的 cpu / mem / net / proc 四色框）。平时压暗，聚焦时用原色。
PANELS = ("sessions", "chat", "files", "git", "agents", "terminal")


def _box_variables(colors: tuple[str, ...], background: str) -> dict[str, str]:
    base = Color.parse(background)
    variables: dict[str, str] = {}
    for name, value in zip(PANELS, colors, strict=True):
        variables[f"box-{name}"] = base.blend(Color.parse(value), 0.5).hex
        variables[f"box-{name}-focus"] = value
    return variables


def _quiet_boxes(theme: Theme) -> dict[str, str]:
    """没有分面板配色的主题：边框统一用 panel 色，聚焦用主色。"""
    panel, primary = theme.panel or theme.primary, theme.primary
    return {f"box-{name}": panel for name in PANELS} | {
        f"box-{name}-focus": primary for name in PANELS
    }


# 主题没定义面板颜色时（Textual 自带的主题）的缺省值
DEFAULT_VARIABLES = _quiet_boxes(XSGENT_DARK_THEME)


def _palette(
    name: str,
    *,
    fg: str,
    primary: str,
    blue: str,
    accent: str,
    green: str,
    yellow: str,
    red: str,
    boxes: tuple[str, ...] | None = None,
    light: tuple[str, str, str, str] | None = None,
) -> Theme:
    """由一组终端配色生成主题。

    深色一律纯黑底（同 btop 关掉 theme_background）；浅色由 light 给出 底 / 面 / 悬停 / 边框 四色。
    boxes 依次是 会话、对话、目录、Git、子代理、终端 的边框色，缺省从配色里取。
    """
    background, surface, boost, panel = light or ("#000000", "#121314", "#26282c", "#3a4250")
    return Theme(
        name=name,
        primary=primary,
        secondary=blue,
        accent=accent,
        foreground=fg,
        background=background,
        surface=surface,
        panel=panel,
        boost=boost,
        success=green,
        warning=yellow,
        error=red,
        dark=light is None,
        variables=_box_variables(boxes or (green, primary, yellow, blue, red, accent), background),
    )


# 配色取自 btop 自带的同名主题（前景、强调与仪表色），按这里的用途归位
_BTOP_STYLE_THEMES: tuple[Theme, ...] = (
    _palette(
        "btop",
        fg="#cccccc",
        primary="#e06c6c",
        blue="#8f8ad6",
        accent="#d6c26a",
        green="#4fd17c",
        yellow="#d9b84a",
        red="#f25f5f",
        boxes=("#7f9f85", "#b57575", "#a3a36f", "#8a85cc", "#c08a5a", "#6fa3a3"),
    ),
    _palette(
        "dracula",
        fg="#f8f8f2",
        primary="#ff79c6",
        blue="#8be9fd",
        accent="#bd93f9",
        green="#50fa7b",
        yellow="#f1fa8c",
        red="#ff5555",
    ),
    _palette(
        "tokyo-night",
        fg="#cfc9c2",
        primary="#7dcfff",
        blue="#7aa2f7",
        accent="#bb9af7",
        green="#9ece6a",
        yellow="#e0af68",
        red="#f7768e",
    ),
    _palette(
        "catppuccin-mocha",
        fg="#cdd6f4",
        primary="#cba6f7",
        blue="#89b4fa",
        accent="#f5c2e7",
        green="#a6e3a1",
        yellow="#f9e2af",
        red="#f38ba8",
    ),
    _palette(
        "gruvbox",
        fg="#ebdbb2",
        primary="#fe8019",
        blue="#83a598",
        accent="#d3869b",
        green="#b8bb26",
        yellow="#fabd2f",
        red="#fb4934",
    ),
    _palette(
        "nord",
        fg="#d8dee9",
        primary="#88c0d0",
        blue="#81a1c1",
        accent="#b48ead",
        green="#a3be8c",
        yellow="#ebcb8b",
        red="#d5737d",
    ),
    _palette(
        "everforest",
        fg="#d3c6aa",
        primary="#a7c080",
        blue="#7fbbb3",
        accent="#d699b6",
        green="#83c092",
        yellow="#dbbc7f",
        red="#e67e80",
    ),
    _palette(
        "kanagawa",
        fg="#dcd7ba",
        primary="#7e9cd8",
        blue="#7fb4ca",
        accent="#957fb8",
        green="#98bb6c",
        yellow="#e6c384",
        red="#ff5d62",
    ),
    _palette(
        "rose-pine",
        fg="#e0def4",
        primary="#ebbcba",
        blue="#9ccfd8",
        accent="#c4a7e7",
        green="#6fb3c9",
        yellow="#f6c177",
        red="#eb6f92",
    ),
    _palette(
        "onedark",
        fg="#abb2bf",
        primary="#61afef",
        blue="#56b6c2",
        accent="#c678dd",
        green="#98c379",
        yellow="#e5c07b",
        red="#e06c75",
    ),
    _palette(
        "monokai",
        fg="#f8f8f2",
        primary="#fd971f",
        blue="#66d9ef",
        accent="#ae81ff",
        green="#a6e22e",
        yellow="#e6db74",
        red="#ff4f8b",
    ),
    _palette(
        "solarized-dark",
        fg="#a9b7b8",
        primary="#2aa198",
        blue="#3d98dc",
        accent="#7f85d6",
        green="#8fa300",
        yellow="#c79a1b",
        red="#ea5450",
    ),
    _palette(
        "matrix",
        fg="#b9f6c5",
        primary="#00e65b",
        blue="#5fd7a7",
        accent="#b6f04a",
        green="#00c853",
        yellow="#d4e157",
        red="#ff6e5a",
        boxes=("#00a844", "#00e65b", "#4caf7a", "#5fd7a7", "#9ccc65", "#2e9e5b"),
    ),
    _palette(
        "catppuccin-latte",
        fg="#3c3f55",
        primary="#7a35d6",
        blue="#1a5ad0",
        accent="#a8327f",
        green="#2c7a1e",
        yellow="#8f5a00",
        red="#c40d35",
        light=("#eff1f5", "#e6e9ef", "#dce0e8", "#bcc0cc"),
    ),
    _palette(
        "gruvbox-light",
        fg="#3c3836",
        primary="#a83a02",
        blue="#076678",
        accent="#8f3f71",
        green="#66610a",
        yellow="#855200",
        red="#9d0006",
        light=("#fbf1c7", "#f4e8be", "#ebdbb2", "#cbbb96"),
    ),
    _palette(
        "solarized-light",
        fg="#3f535a",
        primary="#a83c10",
        blue="#1a69a3",
        accent="#5a5fb0",
        green="#5c6a00",
        yellow="#806000",
        red="#c02825",
        light=("#fdf6e3", "#f5eed9", "#eee8d5", "#cfc8b0"),
    ),
)
for _theme in (XSGENT_DARK_THEME, XSGENT_LIGHT_THEME):
    _theme.variables.update(_quiet_boxes(_theme))
THEMES: tuple[Theme, ...] = (XSGENT_DARK_THEME, XSGENT_LIGHT_THEME, *_BTOP_STYLE_THEMES)


# 控件里的 Rich 文本按历史默认深色主题的颜色写死；绘制时按“这个颜色代表什么”换成当前主题的对应色，
# 这样切换配色立即生效，也不必让每个控件各自记住颜色。
_LEGACY_ROLE_COLORS: tuple[tuple[str, str], ...] = (
    ("#d97757", "primary"),
    ("#6cb6ff", "secondary"),
    ("#e5a93c", "accent"),
    ("#3fb950", "success"),
    ("#d29922", "warning"),
    ("#f85149", "error"),
)


def _role_colors(theme: Theme) -> dict[ColorTriplet | None, RichColor]:
    base = XSGENT_DARK_THEME
    roles = ("primary", "secondary", "accent", "success", "warning", "error")
    pairs = [(getattr(base, role), getattr(theme, role)) for role in roles]
    pairs.extend((old, getattr(theme, role)) for old, role in _LEGACY_ROLE_COLORS)
    if not theme.dark:
        pairs.append(("#8b949e", "#656d76"))
    return {
        RichColor.parse(old).triplet: RichColor.from_rgb(*Color.parse(new).rgb)
        for old, new in pairs
        if old and new
    }


class ThemePalette(LineFilter):
    """把文字里默认主题的颜色换成给定主题里同一角色的颜色。"""

    def __init__(self, theme: Theme) -> None:
        super().__init__()
        self.theme = theme
        self._colors = _role_colors(theme)
        self._styles: dict[Style, Style] = {}

    def _restyle(self, style: Style) -> Style:
        cached = self._styles.get(style)
        if cached is None:
            color = self._colors.get(style.color.triplet) if style.color is not None else None
            cached = style if color is None else style + Style(color=color)
            if len(self._styles) > 4096:  # 图片般的内容会产生大量样式：别让缓存无限长
                self._styles.clear()
            self._styles[style] = cached
        return cached

    def apply(self, segments: list[Segment], background: Color) -> list[Segment]:
        del background
        return [
            segment
            if segment.style is None
            else segment._replace(style=self._restyle(segment.style))
            for segment in segments
        ]


def key_button(key: str, label: str) -> Text:
    """顶栏与会话列表里的文字按钮：强调色的按键 + 名称。"""
    return Text.assemble((f" {key}", "#e5a93c"), f" {label}")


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
