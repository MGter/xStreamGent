"""设计稿 0018：Web 文件 @ 引用、系统提示词折叠提示与界面清理测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.turns import system_prompt_preview
from xsgent.app.view.formatting import opens_by_default
from xsgent.config import Settings
from xsgent.tui.widgets import SystemLine
from xsgent.web.transcript import WebRenderer

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "xsgent" / "web" / "static"


def test_system_prompt_preview_has_no_fold_hint_text(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    settings = Settings(api_key=SecretStr("test"))
    preview = system_prompt_preview(settings, session, tmp_path, None, None)
    first_line = preview.partition("\n")[0]
    assert first_line.startswith("系统提示词（")
    assert "点击展开" not in first_line
    assert not opens_by_default(preview, folded=True)


def test_web_renderer_info_folded_sets_open_false(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    renderer = WebRenderer(session, lambda _: None)
    renderer.info("系统提示词\n第一行\n第二行", folded=True)
    renderer.info("普通短消息\n第一行\n第二行")
    assert renderer.items[0].data["open"] is False
    assert renderer.items[1].data["open"] is True


def test_tui_system_line_fold_hint_toggles() -> None:
    folded = SystemLine("系统提示词（100 字符）\n正文内容", kind="info", folded=True)
    assert not folded.is_expanded
    assert "[点击展开]" in folded._summary.plain
    assert "[点击收起]" in folded._details.plain

    short = SystemLine("命令输出\n第一行\n第二行", kind="info")
    assert short.is_expanded
    assert "[点击展开]" not in short._summary.plain
    assert "[点击收起]" not in short._details.plain


def test_web_static_0018_ui_cleanup_and_at_ref_markers() -> None:
    app_js = (STATIC_DIR / "js" / "app.js").read_text(encoding="utf-8")
    panels_js = (STATIC_DIR / "js" / "panels.js").read_text(encoding="utf-8")
    viewer_js = (STATIC_DIR / "js" / "viewer.js").read_text(encoding="utf-8")
    welcome_js = (STATIC_DIR / "js" / "welcome.js").read_text(encoding="utf-8")
    chat_js = (STATIC_DIR / "js" / "chat.js").read_text(encoding="utf-8")
    app_css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")

    # 顶栏去掉搜索按钮，新增右上角 help 图标；左下角去掉设置与快捷键按钮，保留环境条
    assert "const searchBtn =" not in app_js
    assert 'iconButton("help", labelled("help", "快捷键与命令")' in app_js
    # 0046：保留环境按钮，版本检查是并列且可键盘访问的独立按钮。
    assert 'h("div.side-footer-version-row", {}, footerEnvBtn, footerVersion)' in app_js
    assert 'h("button.env-version", {' in app_js
    assert 'onclick: openVersionDialog' in app_js
    assert '}, footerEnvDot, footerEnvText);' in app_js
    assert "quoteToInput(path)" in app_js
    assert "openFolder: openFolderInRight" in app_js

    # 目录行增加 @ 按钮；viewer.js 分支支持 data-at-ref
    assert 'iconButton("at", `引用 ${label} 到输入框`' in panels_js
    assert "if (el.dataset.atRef)" in viewer_js
    assert "el.dataset.openFolder = info.path" in viewer_js

    # 热力图明细与 aria 改用紧凑单位，title 保留完整数字
    assert "const tokText = `${formatCompactTokens(cell.tokens)} tokens`;" in welcome_js
    assert (
        "const ariaText = `${cell.date}：${formatCompactTokens(cell.tokens)} tokens"
        in welcome_js
    )
    assert (
        "const titleText = `${cell.date}：${formatFullInt(cell.tokens)} tokens"
        in welcome_js
    )

    # chat.js 移除重复折叠提示（统一由 CSS 旋转 chevron 指示）并保留 @ 引用渲染 + CSS
    assert 'span.fold-hint' not in chat_js
    assert 'span.msg-fold-hint' not in chat_js
    assert 'details.open ? "点击收起" : "点击展开"' not in chat_js
    assert 'first.includes("点击展开")' not in chat_js
    assert "insertAtCursor(text)" in chat_js
    assert ".body.plain .at-ref" in chat_js
    assert ".prompt-mirror" in app_css
    assert ".fold-hint" not in app_css
    assert ".msg-fold-hint" not in app_css
    assert "details > summary::before" in app_css
    assert "list-style: none;" in app_css


def test_parse_at_refs_behavior_with_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    chat_js = (STATIC_DIR / "js" / "chat.js").read_text(encoding="utf-8")
    start = chat_js.index("const AT_REF_RE =")
    end = chat_js.index("/** 将用户消息纯文本安全渲染")
    snippet = chat_js[start:end].replace("export function parseAtRefs", "function parseAtRefs")
    script = (
        snippet
        + "\nconst out = {\n"
        + '  basic: parseAtRefs("请看 @[src/a.py] 和 @[docs/Design Notes.md]"),\n'
        + r'  escaped: parseAtRefs("含括号 @[a/b\\]c.txt] 结束"),'
        + "\n"
        + '  newline: parseAtRefs("不跨行 @[a\\nb] ok"),\n'
        + "};\nconsole.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert [p["path"] for p in data["basic"] if p["kind"] == "ref"] == [
        "src/a.py",
        "docs/Design Notes.md",
    ]
    assert [p["path"] for p in data["escaped"] if p["kind"] == "ref"] == ["a/b]c.txt"]
    assert [p for p in data["newline"] if p["kind"] == "ref"] == []
