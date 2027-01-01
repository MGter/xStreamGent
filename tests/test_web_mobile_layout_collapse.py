"""移动端布局分离、底部状态条折叠弹层与触控体验 CSS/JS 契约回归测试。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHAT_JS = ROOT / "src" / "xsgent" / "web" / "static" / "js" / "chat.js"
APP_CSS = ROOT / "src" / "xsgent" / "web" / "static" / "app.css"


def test_chat_js_esm_syntax_valid() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable; CI JS syntax check remains mandatory")
    res = subprocess.run(
        [node, "--input-type=module", "--check"],
        input=CHAT_JS.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_mobile_meta_popover_js_contracts() -> None:
    src = CHAT_JS.read_text(encoding="utf-8")
    assert "composer-mobile-meta-btn" in src
    assert "openMobileMetaPopover(" in src
    assert "_closeMobileMetaPopover" in src
    assert "div.mobile-meta-popover" in src
    assert 'event.key === "Escape"' in src
    assert 'document.addEventListener("pointerdown", onOutside, true)' in src
    assert 'this.mobileMetaBtn.setAttribute(' in src
    assert '上下文占用 ${pct}%' in src


def test_mobile_layout_collapse_and_touch_css_contracts() -> None:
    css = APP_CSS.read_text(encoding="utf-8")
    # 桌面端隐藏移动端状态徽章，不影响桌面布局
    assert ".composer-mobile-meta-btn { display: none; }" in css

    # 层叠顺序：状态条规则位于统一紧凑规则之后，确保 --shell-header: 46px 生效
    idx_compact = css.index("@media (max-width: 768px), (pointer: coarse)")
    idx_768 = css.index(
        "@media (max-width: 768px), (pointer: coarse) {\n  :root { --shell-header: 46px; }"
    )
    assert idx_768 > idx_compact

    mobile_block = css[idx_768:]
    # 1. 消息流与输入区物理分离 + 回到底部按钮贴右下角
    assert "flex-direction: column;" in mobile_block
    assert "env(safe-area-inset-bottom)" in mobile_block
    assert ".transcript-wrap > .jump {" in mobile_block
    assert "left: auto;" in mobile_block
    assert "right: 12px;" in mobile_block

    # 2. 折叠底部状态条为单个可点击触发徽章
    assert ".composer-meta-bar {\n    display: none;\n  }" in mobile_block
    assert ".composer-bar .composer-actions .composer-mobile-meta-btn {" in mobile_block

    # 3. 紧凑子标签与小表格
    assert ".pane-head.pane-head-tabs {" in mobile_block
    assert ".markdown table {" in mobile_block
    assert "overflow-x: auto;" in mobile_block
    assert "padding: 5px 10px 5px 0;" in mobile_block

    # 4. 触控舒适度与抑制残留 hover tooltip
    assert "touch-action: manipulation;" in css
    assert "@media (hover: none) and (pointer: coarse)" in css
    assert "display: none !important;" in css
