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
