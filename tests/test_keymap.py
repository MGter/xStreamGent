"""可自定义快捷键：校验规则、持久化，以及在设置页录制并生效。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.tui.keymap import (
    DEFAULT_KEYS,
    key_display,
    load_keymap,
    save_keymap,
    validate_key,
    validate_keymap,
)


@pytest.mark.parametrize("key", ["f7", "ctrl+g", "alt+m", "ctrl+shift+o", "shift+tab", "f11"])
def test_accepts_function_and_modifier_keys(key: str) -> None:
    validate_key(key)


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("ctrl+m", "回车"),  # 终端里 Ctrl+M 就是 CR
        ("ctrl+i", "Tab"),
        ("ctrl+c", "固定"),
        ("ctrl+q", "固定"),
        ("ctrl+a", "行首"),  # 会盖住输入框编辑键
        ("ctrl+s", "保存"),
        ("a", "单个字符"),
        ("alt+f", "识别成"),
        ("escape", "Esc"),
        ("up", "方向"),
    ],
)
def test_rejects_unusable_keys(key: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        validate_key(key)


def test_rejects_duplicate_assignment() -> None:
    keys = {**DEFAULT_KEYS, "maximize": "alt+s"}
    with pytest.raises(ValueError, match="同时分配"):
        validate_keymap(keys)


def test_display_names() -> None:
    assert DEFAULT_KEYS["session.new"] == "alt+n"
    assert DEFAULT_KEYS["expand"] == "ctrl+o"
    assert key_display("alt+n") == "Alt+N"
    assert key_display("ctrl+o") == "Ctrl+O"
    assert key_display("f12") == "F12"
    assert key_display("shift+tab") == "Shift+Tab"
    assert key_display("ctrl+shift+g") == "Ctrl+Shift+G"


def test_session_new_can_rebind_to_ctrl_n(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    validate_key("ctrl+n")
    save_keymap({**DEFAULT_KEYS, "session.new": "ctrl+n"})
    assert load_keymap()["session.new"] == "ctrl+n"


def test_save_only_writes_changes_and_roundtrips(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    assert load_keymap() == DEFAULT_KEYS
    save_keymap({**DEFAULT_KEYS, "maximize": "ctrl+g"})
    assert json.loads((tmp_path / "tui-keys.json").read_text()) == {"maximize": "ctrl+g"}
    assert load_keymap()["maximize"] == "ctrl+g"


def test_invalid_file_falls_back_to_defaults(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    (tmp_path / "tui-keys.json").write_text('{"maximize": "ctrl+m"}')
    assert load_keymap() == DEFAULT_KEYS
    (tmp_path / "tui-keys.json").write_text("not json")
    assert load_keymap() == DEFAULT_KEYS
