"""全局快捷键兼容导出：实现已下沉至 :mod:`xsgent.app.view.keymap`。"""

from xsgent.app.view.keymap import (
    ACTION_IDS,
    ACTIONS,
    DEFAULT_KEYS,
    FIXED_KEYS,
    KeyAction,
    is_function_key,
    key_display,
    load_keymap,
    save_keymap,
    short_label,
    validate_key,
    validate_keymap,
    works_in_terminal,
)

__all__ = [
    "ACTIONS",
    "ACTION_IDS",
    "DEFAULT_KEYS",
    "FIXED_KEYS",
    "KeyAction",
    "is_function_key",
    "key_display",
    "load_keymap",
    "save_keymap",
    "short_label",
    "validate_key",
    "validate_keymap",
    "works_in_terminal",
]
