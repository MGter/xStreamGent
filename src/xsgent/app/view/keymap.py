"""可自定义的全局快捷键：动作清单、按键校验、显示名与持久化（TUI 与 Web 共用）。

键位通过 Textual 的 keymap 机制生效：``XsgentApp.BINDINGS`` 里每个可改的绑定都带
``id``，启动和保存设置时调用 ``App.set_keymap({id: key})`` 覆盖默认键。用户只改过的
那几项写进 ``~/.xsgent/tui-keys.json``，其余跟随默认值（以后改默认键也能自动生效）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from xsgent.app.preferences import write_json
from xsgent.config import xsgent_home


@dataclass(frozen=True)
class KeyAction:
    id: str  # Binding id，也是 tui-keys.json 里的键名
    action: str  # Textual action 字符串
    label: str  # 设置页与顶部栏里的短名称
    default: str  # 默认按键（Textual 键名，如 "alt+s"、"ctrl+o"）
    description: str  # 设置页与帮助页里的一句话说明（设置页单行显示，宜短）


# 默认用 Alt+字母，两端通用：VS Code 的 Ctrl+Shift+E、Ctrl+`、Ctrl+, 在多数终端里发不出来。
# 避开 Alt+B / Alt+F（Textual 解析成 Ctrl+←/→）和 Alt+标点（丢掉 Alt）。
ACTIONS: tuple[KeyAction, ...] = (
    KeyAction("session.new", "new_session", "新建会话", "alt+n", "在当前项目新建会话"),
    KeyAction(
        "panel.sessions", "explore('sessions')", "会话", "alt+s", "定位会话列表；再按一次开关"
    ),
    KeyAction("panel.chat", "explore('chat')", "对话", "alt+i", "定位对话面板；再按一次开关"),
    KeyAction("panel.files", "explore('files')", "目录", "alt+e", "定位目录面板；再按一次开关"),
    KeyAction("panel.git", "explore('git')", "Git", "alt+g", "定位 Git 面板；再按一次开关"),
    KeyAction(
        "panel.agents", "explore('agents')", "子代理", "alt+a", "定位子代理面板；再按一次开关"
    ),
    KeyAction(
        "panel.metrics",
        "explore('metrics')",
        "统计",
        "alt+m",
        "用量、tok/s 与缓存可视化统计面板；再按一次开关",
    ),
    KeyAction("settings", "settings", "设置", "alt+p", "模型、网络与快捷键设置"),
    KeyAction(
        "panel.terminal", "explore('terminal')", "终端", "alt+j", "定位终端面板；再按一次开关"
    ),
    KeyAction(
        "expand",
        "toggle_expand",
        "展开输出",
        "ctrl+o",
        "展开或收起当前对话里的工具结果与长提示",
    ),
    KeyAction("maximize", "toggle_maximize", "最大化", "alt+z", "最大化当前面板；再按一次还原"),
    KeyAction(
        "permission",
        "cycle_permission",
        "切换权限",
        "shift+tab",
        "read-only ⇄ workspace-write",
    ),
    KeyAction("theme", "pick_theme", "配色", "alt+t", "选择配色（TUI）；Web 切换深浅"),
    KeyAction("help", "show_help", "快捷键速查", "alt+h", "打开或关闭本速查面板"),
)
ACTION_IDS = frozenset(action.id for action in ACTIONS)
DEFAULT_KEYS: dict[str, str] = {action.id: action.default for action in ACTIONS}

# 固定键：保证任何改键都不会让用户失去中断和退出的手段
FIXED_KEYS = {"ctrl+c": "中断 / 退出", "ctrl+q": "退出"}

# 终端里与其他键无法区分的组合（Ctrl+M 就是回车，Ctrl+I 就是 Tab……）以及基础编辑键
_UNUSABLE = {
    "alt+f": "Alt+F 在终端里会被识别成 Ctrl+→",
    "alt+b": "Alt+B 在终端里会被识别成 Ctrl+←",
    "ctrl+m": "Ctrl+M 在终端里就是回车，无法和 Enter 区分",
    "ctrl+j": "Ctrl+J 在终端里就是换行，无法和 Enter 区分",
    "ctrl+i": "Ctrl+I 在终端里就是 Tab，无法区分",
    "ctrl+h": "Ctrl+H 在终端里就是退格，无法区分",
    "ctrl+left_square_bracket": "Ctrl+[ 在终端里就是 Esc，无法区分",
    "ctrl+z": "Ctrl+Z 用于撤销，也常被当作挂起进程",
    "enter": "Enter 用于发送和确认",
    "tab": "Tab 用于补全和切换焦点",
    "escape": "Esc 用于返回和关闭",
    "backspace": "退格用于编辑",
    "delete": "Delete 用于编辑",
    "space": "空格用于输入",
}
# 全局快捷键优先级最高，会盖住输入框、编辑器和面板里的这些键
_SHADOWED = {
    "ctrl+a": "输入框：行首",
    "ctrl+e": "输入框：行尾",
    "ctrl+k": "输入框：删除到行尾",
    "ctrl+u": "输入框：删除到行首 / 文件面板：上翻半页",
    "ctrl+w": "输入框：删除前一个词",
    "ctrl+x": "输入框：剪切",
    "ctrl+v": "输入框：粘贴",
    "ctrl+y": "编辑器：重做",
    "ctrl+d": "文件面板：下翻半页",
    "ctrl+f": "文件面板：下翻一页",
    "ctrl+b": "文件面板：上翻一页",
    "ctrl+s": "保存设置",
    "ctrl+p": "命令面板",
    "ctrl+shift+f": "文件面板：全文搜索",
}
_NAVIGATION = {"up", "down", "left", "right", "home", "end", "pageup", "pagedown", "insert"}
_MODIFIERS = ("ctrl+", "alt+", "meta+", "super+", "hyper+")


def key_display(key: str) -> str:
    """把 Textual 键名转成界面上显示的样子：ctrl+o → Ctrl+O，f12 → F12。"""
    parts = key.split("+")
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "meta": "Meta", "super": "Super"}
    special = {
        "tab": "Tab",
        "escape": "Esc",
        "enter": "Enter",
        "space": "Space",
        "backspace": "Backspace",
        "delete": "Del",
        "pageup": "PgUp",
        "pagedown": "PgDn",
        "home": "Home",
        "end": "End",
        "insert": "Ins",
        "up": "↑",
        "down": "↓",
        "left": "←",
        "right": "→",
    }
    out = [names.get(part, part) for part in parts[:-1]]
    last = parts[-1]
    out.append(special.get(last, last.upper() if len(last) <= 3 else last.title()))
    return "+".join(out)


def is_function_key(key: str) -> bool:
    base = key.rsplit("+", 1)[-1]
    return base.startswith("f") and base[1:].isdigit()


def works_in_terminal(action_id: str, key: str) -> bool:
    """焦点在终端面板里时这个键是否仍归界面：只留定位面板与最大化，其余都给终端里的程序。"""
    if is_function_key(key):
        return True
    return key.startswith("alt+") and (action_id.startswith("panel.") or action_id == "maximize")


def short_label(key: str) -> str:
    """顶栏用的短名：Alt+S 只写 S（顶栏开头统一标了 Alt+）。"""
    base = key.removeprefix("alt+")
    return base.upper() if key != base and len(base) == 1 else key_display(key)


def validate_key(key: str) -> None:
    """检查一个按键能否用作全局快捷键；不行时抛出带原因的 ValueError。"""
    if not key or "," in key or " " in key:
        raise ValueError("请只按一个键或一个组合键")
    if key in FIXED_KEYS:
        raise ValueError(f"{key_display(key)} 固定用于{FIXED_KEYS[key]}，不能改作他用")
    if key in _UNUSABLE:
        raise ValueError(_UNUSABLE[key])
    if key in _SHADOWED:
        raise ValueError(f"{key_display(key)} 已用于{_SHADOWED[key]}")
    base = key.rsplit("+", 1)[-1]
    if base in _NAVIGATION and not key.startswith(_MODIFIERS):
        raise ValueError("方向和翻页键用于浏览，请换一个")
    if key == "shift+tab" or is_function_key(key) or key.startswith(_MODIFIERS):
        return
    raise ValueError("单个字符键会影响正常输入，请用 Alt / Ctrl 组合键或 F 键")


def validate_keymap(keys: Mapping[str, str]) -> None:
    """逐项校验并检查重复：两个动作不能共用一个键。"""
    owner: dict[str, str] = {}
    labels = {action.id: action.label for action in ACTIONS}
    for action_id, key in keys.items():
        if action_id not in ACTION_IDS:
            raise ValueError(f"未知的快捷键动作：{action_id}")
        try:
            validate_key(key)
        except ValueError as exc:
            raise ValueError(f"{labels[action_id]}：{exc}") from None
        if key in owner:
            raise ValueError(
                f"{key_display(key)} 同时分配给了「{labels[owner[key]]}」和「{labels[action_id]}」"
            )
        owner[key] = action_id


def _keys_path() -> Path:
    return xsgent_home() / "tui-keys.json"


def load_keymap() -> dict[str, str]:
    """读取用户键位并与默认值合并；文件缺失或内容无效时整体退回默认键位。"""
    keys = dict(DEFAULT_KEYS)
    try:
        data = json.loads(_keys_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return keys
    if not isinstance(data, dict):
        return keys
    custom = {k: v for k, v in data.items() if k in ACTION_IDS and isinstance(v, str)}
    keys.update(custom)
    # 以后新增的动作可能正好用了用户早先分配出去的键：让新动作避让，不作废用户的键位
    for action in ACTIONS:
        if action.id not in custom and action.default in custom.values():
            letters = "xwyunkolqrdcvm"
            free = (f"alt+{c}" for c in letters if f"alt+{c}" not in keys.values())
            keys[action.id] = next(free, action.default)
    try:
        validate_keymap(keys)
    except ValueError:
        return dict(DEFAULT_KEYS)
    return keys


def save_keymap(keys: Mapping[str, str]) -> None:
    """校验后只保存与默认值不同的项。"""
    merged = {**DEFAULT_KEYS, **keys}
    validate_keymap(merged)
    changes = {k: v for k, v in merged.items() if v != DEFAULT_KEYS[k]}
    write_json(_keys_path(), changes)
