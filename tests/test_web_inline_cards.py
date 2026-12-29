"""验证 Web 端审批与选项询问框已改造为会话内嵌小卡片，不再强制全局弹出。"""

from __future__ import annotations

from pathlib import Path

WEB_STATIC = Path(__file__).resolve().parents[1] / "src" / "xsgent" / "web" / "static"


def test_web_chat_pane_contains_session_prompt_dock() -> None:
    chat_js = (WEB_STATIC / "js" / "chat.js").read_text(encoding="utf-8")
    assert "this.promptDock = h(\"div.session-prompt-dock\"" in chat_js
    assert "this.promptDock," in chat_js


def test_web_app_registers_prompt_dock_resolver() -> None:
    app_js = (WEB_STATIC / "js" / "app.js").read_text(encoding="utf-8")
    assert "setPromptDockResolver" in app_js
    assert "c.session === session)?.promptDock" in app_js


def test_web_dialogs_renders_inline_approval_and_ask_cards() -> None:
    dialogs_js = (WEB_STATIC / "js" / "dialogs.js").read_text(encoding="utf-8")
    assert "export function setPromptDockResolver" in dialogs_js
    assert "function renderInlineApproval(" in dialogs_js
    assert "function renderInlineAsk(" in dialogs_js
    assert "section.inline-prompt-card.approval-card" in dialogs_js
    assert "section.inline-prompt-card.ask-card" in dialogs_js


def test_web_css_defines_inline_prompt_card_styles() -> None:
    css = (WEB_STATIC / "app.css").read_text(encoding="utf-8")
    for selector in (
        ".session-prompt-dock",
        ".inline-prompt-card",
        ".inline-prompt-card.approval-card",
        ".inline-prompt-card.ask-card",
        ".inline-prompt-foot",
    ):
        assert selector in css


def test_escape_unmaximizes_right_sidebar_before_closing_pane() -> None:
    inspector_js = Path("src/xsgent/web/static/js/inspector.js").read_text(encoding="utf-8")
    app_js = Path("src/xsgent/web/static/js/app.js").read_text(encoding="utf-8")

    # inspector.js 中 Esc 必须先还原 maximized，再判断移除多面板/退回 launcher/收起右侧栏
    idx_max = inspector_js.index("if (this.maximized)")
    idx_remove = inspector_js.index("if (this.layout.panes.size > 1 && pane)")
    assert idx_max < idx_remove

    # app.js 全局 Esc 同样在 ui.rightMax 时优先还原右侧栏
    assert 'if (event.key === "Escape" && !dialog && ui.rightMax)' in app_js
    assert "setRightMax(false);" in app_js


def test_prompt_dock_and_suggestions_live_inside_transcript_wrap() -> None:
    chat_js = (WEB_STATIC / "js" / "chat.js").read_text(encoding="utf-8")
    expected_wrap = (
        'this.transcriptWrap = h("div.transcript-wrap", {}, '
        'this.transcript, this.promptDock, this.suggestions, this.jump);'
    )
    assert expected_wrap in chat_js
    assert "openPermissionPopover(" in chat_js
    assert "syncMessageFold(" in chat_js

    css = (WEB_STATIC / "app.css").read_text(encoding="utf-8")
    assert ".transcript-wrap > .session-prompt-dock" in css
    assert ".freeze-banner" in css
    assert ".perm-popover" in css
    assert ".msg-fold-btn" in css


def test_permission_slash_menu_descriptions_cover_all_options() -> None:
    from xsgent.app.view.slash_menu import _PERMISSION_DESCRIPTIONS

    for key in (
        "read-only",
        "workspace-write",
        "danger-full-access",
        "strict-on",
        "strict-off",
        "network-allow",
        "network-deny",
        "forget",
    ):
        assert _PERMISSION_DESCRIPTIONS.get(key), f"missing description for {key}"
