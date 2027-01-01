"""Web 前端真实无头浏览器（Playwright）E2E 测试套件（0038 W2-A0/A1/A2）。

覆盖矩阵（E01–E13）：
- E01: GET / 401 登录表单、POST /login、WebSocket 真实 hello 与零控制台报错
- E02: 唯一输入、确定性假模型流式输出 + 只读工具调用 + SessionStore 成对持久化与刷新恢复
- E03/E04: 真实审批允许/拒绝，marker 文件副作用核对
- E10: 真实设置取消、保存、落盘和重开
- E06: 流式 barrier 期间取消回合，后端任务结算且刷新不复活
- E13: 桌面 1440×900 与窄屏 390×844 布局可达性与零横向溢出

当环境未安装 `playwright` 或 Chromium 浏览器二进制时（且未设置 `XSGENT_E2E_REQUIRE=1`）自动跳过。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_REQUIRE_E2E = os.environ.get("XSGENT_E2E_REQUIRE", "").strip().lower() in ("1", "true", "yes")
if _REQUIRE_E2E:
    import playwright.sync_api as playwright_sync  # type: ignore[import-not-found]
else:
    playwright_sync = pytest.importorskip("playwright.sync_api")

from _web_e2e_support import LiveWebE2EServer, ScriptedStep, make_tool_call  # noqa: E402


def _launch_browser(p: Any) -> Any:
    try:
        return p.chromium.launch(headless=True)
    except Exception as exc:
        if _REQUIRE_E2E:
            raise AssertionError(f"CI 强制 E2E 模式下 Chromium 不可用：{exc}") from exc
        pytest.skip(f"Chromium 浏览器不可用：{exc}")


def _login_and_wait_hello(
    page: Any,
    base_url: str,
    token: str,
) -> tuple[list[str], list[str], list[dict[str, object]]]:
    console_errors: list[str] = []
    page_errors: list[str] = []
    hello_responses: list[dict[str, object]] = []

    def record_frame(frame: str | bytes) -> None:
        try:
            payload = json.loads(frame)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict) or "re" not in payload:
            return
        data = payload.get("data")
        if isinstance(data, dict) and "keys" in data and "version" in data:
            hello_responses.append(data)

    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.on(
        "websocket",
        lambda ws: ws.on("framereceived", record_frame) if ws.url.endswith("/ws") else None,
    )

    response = page.goto(f"{base_url}/", wait_until="networkidle")
    assert response is not None and response.status == 401
    page.locator('input[name="token"]').fill(token)
    # 未登录访问 GET / 预期返回 401，仅过滤此项预期错误
    console_errors[:] = [
        msg for msg in console_errors if not ("Failed to load resource" in msg and "401" in msg)
    ]
    page.get_by_role("button", name="登录").click()
    page.wait_for_url(f"{base_url}/")
    page.wait_for_load_state("networkidle")

    deadline = time.monotonic() + 10.0
    while not hello_responses and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert hello_responses, "WebSocket 未收到真实 hello RPC 响应"
    return console_errors, page_errors, hello_responses


def _send_chat_message(page: Any, text: str) -> None:
    box = page.locator("textarea.prompt, .chat-input textarea, textarea").first
    box.wait_for(state="visible", timeout=5000)
    box.fill(text)
    box.press("Enter")


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = tmp_path / "xsgent_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XSGENT_HOME", str(home))
    yield home


def test_web_e2e_smoke_loads_with_zero_console_errors(
    tmp_path: Path, isolated_home: Path
) -> None:
    """E01: 未授权 401 -> 表单登录 -> 真实 WS hello -> 内嵌卡片槽挂载且零报错。"""
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            assert page.locator(".session-prompt-dock").count() >= 1
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_streaming_readonly_tool_and_persistence(
    tmp_path: Path, isolated_home: Path
) -> None:
    """E02: 确定性假模型流式输出 + 只读工具调用 + SessionStore 持久化与刷新恢复。"""
    del isolated_home

    def script(_messages: list[dict[str, Any]], call_idx: int) -> ScriptedStep:
        if call_idx == 0:
            return ScriptedStep(
                chunks=("正在检查工作区文件…",),
                tool_calls=(make_tool_call("call_e02_1", "read_file", {"path": "sample.txt"}),),
            )
        return ScriptedStep(chunks=("E02_FINAL_ANSWER: ", "hello-from-sample"))

    server = LiveWebE2EServer(tmp_path, script_fn=script)
    (server.root / "sample.txt").write_text("hello-from-sample\n", encoding="utf-8")
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            box = page.locator("textarea.prompt").first
            box.fill("请读取 sample.txt")
            page.get_by_role("button", name="发送", exact=True).click()
            page.get_by_text("E02_FINAL_ANSWER: hello-from-sample").wait_for(timeout=10000)

            # 后端 SessionStore 持久化校验：tool_call_id 成对且仅出现一次
            session_ids = server.store.list_ids()
            assert session_ids, "SessionStore 未持久化任何会话"
            loaded = server.store.load(session_ids[0])
            tool_results = [
                m
                for m in loaded.messages
                if m.get("role") == "tool" and m.get("tool_call_id") == "call_e02_1"
            ]
            assert len(tool_results) == 1

            # 刷新页面后历史恢复无重复
            page.reload(wait_until="networkidle")
            page.get_by_text("E02_FINAL_ANSWER: hello-from-sample").wait_for(timeout=10000)
            assert page.get_by_text("E02_FINAL_ANSWER: hello-from-sample").count() == 1
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


@pytest.mark.parametrize("allowed", [True, False], ids=["allow-once", "reject"])
def test_web_e2e_real_approval_controls_write(
    tmp_path: Path, isolated_home: Path, allowed: bool
) -> None:
    """E03/E04: real ApprovalService; the marker is written only after actual approval."""
    del isolated_home

    def script(_messages: list[dict[str, Any]], call_idx: int) -> ScriptedStep:
        if call_idx == 0:
            return ScriptedStep(tool_calls=(make_tool_call("call_e03", "write_file", {
                "path": "marker.txt", "content": "approved-marker",
                "sandbox_permissions": "workspace-write",
                "justification": "write a test marker inside the temporary workspace",
            }),))
        return ScriptedStep(chunks=("E03_SETTLED",))

    server = LiveWebE2EServer(tmp_path, script_fn=script)
    session = server.store.create(server.root)
    session.set_title("Approval E2E")
    session.set_permission("read-only")
    marker = server.root / "marker.txt"
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            page.evaluate("(sid) => location.hash = sid", session.id)
            page.wait_for_function(
                "(sid) => location.hash === '#' + sid", arg=session.id
            )
            page.get_by_role("textbox", name="输入消息").wait_for(state="visible")
            # The sidebar route is asynchronous: wait for the actual target session.open reply.
            page.wait_for_function(
                "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                arg=session.id,
            )
            _send_chat_message(page, "Create the test marker")
            approval_card = page.get_by_role("region", name="需要审批").or_(
                page.locator("dialog.approval")
            )
            approval_card.wait_for(state="visible", timeout=10000)
            assert not marker.exists()
            approval_card.get_by_role(
                "button", name="允许一次 (y)" if allowed else "拒绝 (n)", exact=True
            ).click()
            page.locator("p").filter(has_text="E03_SETTLED").first.wait_for(timeout=10000)
            approval_card.wait_for(state="hidden", timeout=5000)
            assert marker.exists() is allowed
            if allowed:
                assert marker.read_text(encoding="utf-8") == "approved-marker"
            loaded = server.store.load(session.id)
            results = [m for m in loaded.messages
                       if m.get("role") == "tool" and m.get("tool_call_id") == "call_e03"]
            assert len(results) == 1
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_stream_cancel_settles_backend(
    tmp_path: Path, isolated_home: Path
) -> None:
    """E06: 模型停在 stream barrier 时点击取消，后端结算且刷新不复活。"""
    del isolated_home
    started = threading.Event()
    never_release = threading.Event()

    def script(_messages: list[dict[str, Any]], _call_idx: int) -> ScriptedStep:
        return ScriptedStep(
            chunks=("开始流式输出…",),
            on_started=started,
            wait_before_complete=never_release,
        )

    server = LiveWebE2EServer(tmp_path, script_fn=script)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            _send_chat_message(page, "执行长流任务")
            assert started.wait(timeout=8.0), "假模型未进入流式阶段"
            cancel_btn = page.get_by_role("button", name="停止当前回合", exact=True)
            cancel_btn.wait_for(state="visible", timeout=5000)
            cancel_btn.click()

            # 等待后端视图任务结束
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                running = server.running_views()
                if not running:
                    break
                time.sleep(0.05)
            assert not server.running_views()
            page.reload(wait_until="networkidle")
            assert not server.running_views()
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        never_release.set()
        server.stop()


@pytest.mark.parametrize(
    ("width", "height"),
    [(1440, 900), (390, 844)],
    ids=["desktop-1440x900", "mobile-390x844"],
)
def test_web_e2e_responsive_layout_no_horizontal_overflow(
    tmp_path: Path, isolated_home: Path, width: int, height: int
) -> None:
    """E13: 桌面与窄屏视口加载、主输入区可达、无非预期横向溢出。"""
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": width, "height": height})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            assert overflow <= 2, f"视口 {width}x{height} 存在横向溢出：{overflow}px"
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_settings_cancel_save_persistence(
    tmp_path: Path, isolated_home: Path
) -> None:
    """E10: cancel does not write; save updates the target session and survives reopen."""
    from xsgent.persona import load_identity

    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    session = server.store.create(server.root)
    session.set_title("Settings E2E")
    original_name = server.settings.user_name
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            page.evaluate("(sid) => location.hash = sid", session.id)
            page.wait_for_function(
                "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                arg=session.id,
            )

            def open_identity() -> Any:
                page.locator('button[data-hint="settings"]').click()
                box = page.locator("dialog.settings")
                box.wait_for(state="visible")
                box.get_by_role("button", name="身份", exact=True).click()
                return box

            box = open_identity()
            box.get_by_label("你的名字").fill("Discarded E2E")
            box.get_by_role("button", name="取消", exact=True).click()
            page.get_by_role("button", name="放弃修改", exact=True).click()
            box.wait_for(state="hidden")
            assert load_identity().get("user_name", original_name) == original_name

            box = open_identity()
            box.get_by_label("你的名字").fill("Saved E2E")
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            assert load_identity()["user_name"] == "Saved E2E"
            assert server.store.load(session.id).user_name == "Saved E2E"

            box = open_identity()
            assert box.get_by_label("你的名字").input_value() == "Saved E2E"
            box.get_by_role("button", name="取消", exact=True).click()
            box.wait_for(state="hidden")
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_permission_popover_real_state_and_stale_confirmation(
    tmp_path: Path, isolated_home: Path
) -> None:
    """Real permission RPC, capability status, rule deletion, and stale-session guard."""
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    first = server.store.create(server.root)
    first.set_title("Permission A")
    first.add_approval_rule("test-ui-rule")
    second = server.store.create(server.root)
    second.set_title("Permission B")
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )

            # Hello does not mean the initial session.open has finished. Let the
            # initial visible session settle before starting navigation in this test.
            page.wait_for_function(
                "() => ['Permission A', 'Permission B'].includes("
                "document.querySelector('.bc-title')?.textContent)"
            )

            def go_session(session_id: str) -> None:
                title = "Permission A" if session_id == first.id else "Permission B"
                page.evaluate("(sid) => location.hash = sid", session_id)
                page.wait_for_function(
                    "([sid, title]) => import('/static/js/api.js').then(m => "
                    "m.state.meta?.id === sid && "
                    "document.querySelector('.bc-title')?.textContent === title)",
                    arg=[session_id, title],
                )

            go_session(first.id)
            page.locator("button.chip.perm").click()
            pop = page.get_by_role("dialog", name="权限与沙箱策略")
            pop.wait_for(state="visible")
            assert pop.get_by_role("radio", name="工作区可写", exact=False).get_attribute(
                "aria-checked"
            ) == "true"
            net_switch = pop.get_by_role("switch", name="允许沙箱内联网", exact=False)
            strict_switch = pop.get_by_role("switch", name="请求严格隔离", exact=False)
            assert pop.locator("button.perm-sub-switch").is_disabled()
            assert pop.locator(".perm-sub-switch-wrap").get_attribute("aria-hidden") == "true"
            strict_switch.click()
            pop.locator('[role="switch"][aria-checked="true"]').filter(
                has_text="请求严格隔离"
            ).wait_for()
            assert server.store.load(first.id).permission.strict_isolation
            assert pop.get_by_role("radio", name="完全访问", exact=False).is_disabled()
            net_switch.click()
            page.locator("dialog.small").get_by_role("button", name="允许联网", exact=True).click()
            pop.locator('[role="switch"][aria-checked="true"]').filter(
                has_text="允许沙箱内联网"
            ).wait_for()
            assert server.store.load(first.id).permission.network_mode == "allow"
            pop.get_by_role("button", name="清除本会话「始终允许」规则").click()
            page.get_by_role("button", name="清除规则", exact=True).click()
            page.get_by_text("已撤销 1 条本会话审批规则").wait_for()
            assert not server.store.load(first.id).approval_rules
            strict_switch.click()
            page.get_by_role("button", name="关闭严格隔离", exact=True).click()
            pop.locator('[role="switch"][aria-checked="false"]').filter(
                has_text="请求严格隔离"
            ).wait_for()
            assert not server.store.load(first.id).permission.strict_isolation
            # A pending full-access confirmation cannot change either session after navigation.
            pop.get_by_role("radio", name="完全访问", exact=False).click()
            confirm = page.locator("dialog.small")
            confirm.wait_for()
            go_session(second.id)
            confirm.get_by_role("button", name="切换到完全访问", exact=True).click()
            confirm.wait_for(state="hidden")
            assert server.store.load(first.id).permission.preset_name == "workspace-write"
            assert server.store.load(second.id).permission.preset_name == "workspace-write"
            assert pop.count() == 0
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_fold_message_and_composer(
    tmp_path: Path, isolated_home: Path
) -> None:
    """Long drafts are never truncated; user and assistant folds have different defaults."""
    del isolated_home
    answer = "\n".join(f"Answer line {i}" for i in range(14))
    question = "\n".join(f"User line {i}" for i in range(14))
    server = LiveWebE2EServer(
        tmp_path,
        script_fn=lambda _messages, _idx: ScriptedStep(chunks=(answer,)),
    )
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            draft = page.get_by_role("textbox", name="输入消息")
            draft.fill(question)
            fold = page.locator("button.composer-fold-btn")
            fold.wait_for(state="visible")
            fold.click()
            assert fold.get_attribute("aria-expanded") == "false"
            assert draft.input_value() == question
            fold.click()
            assert fold.get_attribute("aria-expanded") == "true"
            assert draft.input_value() == question
            page.locator("button[aria-label='发送']").click()
            user = page.locator("article.user").last
            assistant = page.locator("article.assistant").last
            assistant.locator(".msg-fold-btn").wait_for(timeout=10000)
            user.locator(".body.is-collapsed").wait_for()
            assert user.locator(".msg-fold-btn").get_attribute("aria-expanded") == "false"
            assert assistant.locator(".msg-fold-btn").get_attribute("aria-expanded") == "true"
            user.locator(".msg-fold-btn").click()
            assert "User line 13" in user.locator(".body").inner_text()
            assistant.locator(".msg-fold-btn").click()
            assert assistant.locator(".body.is-collapsed").count() == 1
            assistant.locator(".msg-fold-btn").click()
            assert "Answer line 13" in assistant.locator(".body").inner_text()
            assert page.evaluate(
                """() => {
                  const wrap = document.querySelector('.transcript-wrap');
                  return [...wrap.children].filter(x => !x.classList.contains('transcript-cached'))
                    .map(x => x.className.split(' ')[0]).slice(0, 3).join(',')
                }"""
            ) == "transcript,session-prompt-dock,suggestions"
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_preset_catalog_skin_and_avatars(tmp_path: Path, isolated_home: Path) -> None:
    """41-B: actual catalog drives built-ins and discovers a new avatar group."""
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            theme = page.locator('#topbar [data-hint="theme"]')
            theme.click()
            menu = page.locator(".skin-menu")
            menu.wait_for(state="visible")
            assert menu.locator("button.skin-option").count() == 7
            menu.get_by_role("menuitemradio", name="P5R 怪盗团", exact=False).click()
            assert page.locator("html").get_attribute("data-skin") == "p5r"
            assert page.locator("html").get_attribute("data-variant") == "comic"
            theme.click()
            menu.get_by_role("menuitemradio", name="晨雾白昼", exact=False).click()
            assert page.locator("html").get_attribute("data-theme") == "light"
            page.reload(wait_until="networkidle")
            assert page.locator("html").get_attribute("data-skin") == "prism"
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_text("设置头像与角色身份…", exact=True).click()
            dialog = page.locator(".avatar-dialog")
            dialog.wait_for(state="visible")
            dialog.locator(".avatar-preset").first.wait_for(state="visible")
            assert dialog.locator(".avatar-preset").count() == 32
            assert dialog.locator(".avatar-preset-grid").count() == 5
            dialog.get_by_role("button", name="取消", exact=True).click()
            pack = isolated_home / "presets" / "avatars" / "local-test"
            pack.mkdir(parents=True)
            # Reuse a bundled static image, without generating or loading external assets.
            source = (
                Path(__file__).resolve().parents[1]
                / "src/xsgent/web/static/avatars/p5r/joker-mask.png"
            )
            (pack / "picture.png").write_bytes(source.read_bytes())
            (pack / "manifest.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "kind": "avatars",
                        "id": "local-test",
                        "name": "Local Test",
                        "items": [
                            {"id": "pic", "label": "Test Picture", "file": "picture.png"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_text("设置头像与角色身份…", exact=True).click()
            custom = dialog.get_by_role("button", name="预览预设 Local Test Test Picture")
            custom.wait_for(state="visible")
            assert dialog.locator(".avatar-preset").count() == 33
            selected = isolated_home / "avatars" / "user.png"
            custom.click()
            dialog.get_by_text("待保存：", exact=False).wait_for(state="visible")
            assert not selected.exists()
            dialog.get_by_role("button", name="取消", exact=True).click()
            assert not selected.exists()
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_text("设置头像与角色身份…", exact=True).click()
            custom.click()
            dialog.get_by_text("待保存：", exact=False).wait_for(state="visible")
            dialog.get_by_role("button", name="保存设定", exact=True).click()
            dialog.wait_for(state="detached")
            assert selected.is_file()
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_custom_skin_tokens_and_delete_fallback(
    tmp_path: Path, isolated_home: Path
) -> None:
    """41-C/D: actual imported skin, shared comic renderer, persistence and deletion."""
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            root = page.locator("html")
            theme = page.locator('#topbar [data-hint="theme"]')

            def select_skin(name: str, skin_id: str) -> None:
                theme.click()
                menu = page.locator(".skin-menu")
                menu.get_by_role("menuitemradio", name=name, exact=False).click()
                assert root.get_attribute("data-skin") == skin_id

            def css(name: str) -> str:
                return page.evaluate(
                    "(key) => getComputedStyle(document.documentElement)"
                    ".getPropertyValue(key).trim()", name
                )

            # Built-in baseline colors from 6266798, not from the new JSON itself.
            for skin_id, name, bg, primary in [
                ("nebula", "星云微光", "#0b0c10", "#63a4ff"),
                ("aurora", "极光海雾", "#090c10", "#38bdf8"),
                ("dusk", "暮色琥珀", "#0c0b0b", "#f59e0b"),
                ("jade", "幽林薄雾", "#090c0a", "#10b981"),
                ("amethyst", "紫晶星尘", "#0b0a0f", "#a855f7"),
                ("p5r", "P5R 怪盗团", "#08080a", "#e60012"),
                ("prism", "晨雾白昼", "#fafafa", "#4f46e5"),
            ]:
                select_skin(name, skin_id)
                assert css("--bg") == bg
                assert css("--primary") == primary
                expected_variant = "comic" if skin_id == "p5r" else "standard"
                assert root.get_attribute("data-variant") == expected_variant

            # API is 41-D; management UI is intentionally not part of this slice.
            headers = {"origin": server.base_url, "content-type": "application/json"}
            manifest = {
                "schemaVersion": 1, "kind": "skin", "id": "cyan-comic", "name": "Cyan Comic",
                "mode": "dark", "variant": "comic",
                "tokens": {"bg": "#101418", "primary": "#00e5ff", "radius": 13},
            }
            imported = page.request.post(
                f"{server.base_url}/api/presets/import", data=json.dumps(manifest), headers=headers
            )
            assert imported.status == 201, imported.text()
            select_skin("Cyan Comic", "cyan-comic")
            assert root.get_attribute("data-variant") == "comic"
            assert css("--primary") == "#00e5ff"
            assert css("--radius") == "13px"
            assert page.locator("#topbar").evaluate(
                "(el) => getComputedStyle(el).borderBottomColor"
            ) == "rgb(0, 229, 255)"
            page.reload(wait_until="networkidle")
            page.locator('html[data-variant="comic"][style*="--primary: #00e5ff"]').wait_for(
                state="attached"
            )
            select_skin("晨雾白昼", "prism")
            assert root.get_attribute("data-variant") == "standard"
            assert css("--primary") == "#4f46e5"
            assert css("--radius") != "13px"
            select_skin("Cyan Comic", "cyan-comic")
            deleted = page.request.delete(
                f"{server.base_url}/api/presets/skin/cyan-comic", headers=headers
            )
            assert deleted.status == 200
            theme.click()  # opening the menu performs authoritative reconciliation
            page.locator("html[data-skin=nebula]").wait_for(state="attached")
            assert root.get_attribute("data-variant") == "standard"
            assert css("--primary") == "#63a4ff"
            assert css("--radius") != "13px"
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_manage_presets_import_export_delete(
    tmp_path: Path, isolated_home: Path
) -> None:
    """41-E: browser file import, download, crop/ZIP group creation, avatar independence."""
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_role("menuitem", name="管理外观预设…").click()
            dialog = page.locator(".preset-manager-dialog")
            dialog.wait_for(state="visible")
            refresh = dialog.get_by_role("button", name="刷新预设目录")
            playwright_sync.expect(refresh).to_be_enabled()
            manifest = {
                "schemaVersion": 1, "kind": "skin", "id": "test-cyan", "name": "Test Cyan",
                "mode": "dark", "variant": "comic",
                "tokens": {"bg": "#101418", "primary": "#00e5ff", "radius": 13},
            }
            dialog.locator('input[type="file"][accept^=".json"]').set_input_files({
                "name": "skin.json", "mimeType": "application/json",
                "buffer": json.dumps(manifest).encode(),
            })
            row = dialog.locator('[data-preset-id="test-cyan"]')
            row.wait_for(state="visible")
            assert page.locator("html").get_attribute("data-skin") != "test-cyan"
            dialog.get_by_role("button", name="立即应用").click()
            assert page.locator("html").get_attribute("data-skin") == "test-cyan"
            with page.expect_download() as downloaded:
                row.get_by_role("button", name="导出").click()
            export_path = tmp_path / "exported.json"
            downloaded.value.save_as(export_path)
            assert json.loads(export_path.read_text(encoding="utf-8"))["id"] == "test-cyan"
            row.get_by_role("button", name="删除").click()
            page.locator("dialog.small").get_by_role("button", name="删除").click()
            row.wait_for(state="detached")
            page.locator("html[data-skin=nebula]").wait_for(state="attached")
            assert not (isolated_home / "presets/skins/test-cyan").exists()
            dialog.get_by_role("button", name="从图片创建头像组").click()
            dialog.get_by_role("textbox", name="头像组名称").fill("My Cats")
            source = (
                Path(__file__).resolve().parents[1]
                / "src/xsgent/web/static/avatars/p5r/joker-mask.png"
            )
            dialog.locator('input[type="file"][multiple]').set_input_files(str(source))
            dialog.get_by_role("button", name="创建并导入").click()
            group = dialog.locator('[data-preset-id="my-cats"]')
            group.wait_for(state="visible")
            with page.expect_download() as downloaded_group:
                group.get_by_role("button", name="导出").click()
            zip_path = tmp_path / "exported.zip"
            downloaded_group.value.save_as(zip_path)
            assert zip_path.read_bytes().startswith(b"PK")
            dialog.get_by_role("button", name="关闭", exact=True).click()
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_text("设置头像与角色身份…", exact=True).click()
            avatar = page.locator(".avatar-dialog")
            avatar.get_by_role("button", name="预览预设 My Cats joker-mask").click()
            avatar.get_by_text("待保存：", exact=False).wait_for(state="visible")
            selected = isolated_home / "avatars/user.png"
            assert not selected.exists()
            avatar.get_by_role("button", name="保存设定", exact=True).click()
            avatar.wait_for(state="detached")
            assert selected.is_file()
            avatar_bytes = selected.read_bytes()
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_text("设置头像与角色身份…", exact=True).click()
            avatar.get_by_role("button", name="管理预设…").click()
            page.set_viewport_size({"width": 390, "height": 844})
            assert dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
            group = dialog.locator('[data-preset-id="my-cats"]')
            group.get_by_role("button", name="删除").click()
            page.locator("dialog.small").get_by_role("button", name="删除").click()
            group.wait_for(state="detached")
            assert selected.read_bytes() == avatar_bytes
            dialog.locator('input[type="file"][accept^=".json"]').set_input_files(str(zip_path))
            group.wait_for(state="visible")
            playwright_sync.expect(refresh).to_be_enabled()
            dialog.get_by_role("button", name="关闭", exact=True).click()
            avatar.get_by_role("button", name="预览预设 My Cats joker-mask").wait_for(
                state="visible"
            )
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_preset_write_unknown_requires_catalog_refresh(
    tmp_path: Path, isolated_home: Path
) -> None:
    """丢失写入响应且目录刷新失败时，不自动重试或假装成功。"""
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context()
            page = context.new_page()
            _, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            page.locator('#topbar [data-hint="theme"]').click()
            page.get_by_role("menuitem", name="管理外观预设…").click()
            dialog = page.locator(".preset-manager-dialog")
            refresh = dialog.get_by_role("button", name="刷新预设目录")
            playwright_sync.expect(refresh).to_be_enabled()
            writes = []

            def lose_response(route: Any) -> None:
                result = route.fetch()
                writes.append(result.status)
                route.abort()

            page.route("**/api/presets/import", lose_response)
            page.route("**/api/presets", lambda route: route.abort())
            manifest = {
                "schemaVersion": 1, "kind": "skin", "id": "unknown-write", "name": "Unknown",
                "mode": "dark", "variant": "standard", "tokens": {"primary": "#63a4ff"},
            }
            dialog.locator('input[type="file"][accept^=".json"]').set_input_files({
                "name": "skin.json", "mimeType": "application/json",
                "buffer": json.dumps(manifest).encode(),
            })
            dialog.get_by_text("预设操作结果或目录尚未确认", exact=False).wait_for(
                state="visible"
            )
            playwright_sync.expect(refresh).to_be_enabled()
            import_btn = dialog.get_by_role("button", name="导入 JSON / ZIP")
            playwright_sync.expect(import_btn).to_be_disabled()
            assert writes == [201]
            assert "操作结果未知" in dialog.locator(".preset-mgr-status").inner_text()
            assert (isolated_home / "presets/skins/unknown-write/manifest.json").is_file()
            page.unroute("**/api/presets")
            refresh.click()
            dialog.locator('[data-preset-id="unknown-write"]').wait_for(state="visible")
            playwright_sync.expect(import_btn).to_be_enabled()
            assert writes == [201]
            assert page.locator("html").get_attribute("data-skin") != "unknown-write"
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_settings_cross_tab_cas_preserves_stale_draft(
    tmp_path: Path,
    isolated_home: Path,
) -> None:
    """E11: independent browsers edit one revision; stale save cannot overwrite."""
    from xsgent.persona import load_identity

    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            contexts = [
                browser.new_context(viewport={"width": 1440, "height": 900}) for _ in range(2)
            ]
            pages = [context.new_page() for context in contexts]
            for page in pages:
                _login_and_wait_hello(page, server.base_url, server.token)
                page.locator('button[data-hint="settings"]').click()
                box = page.locator("dialog.settings")
                box.wait_for(state="visible")
                box.get_by_role("button", name="身份", exact=True).click()

            first, second = [page.locator("dialog.settings") for page in pages]
            first.get_by_label("你的名字").fill("CAS winner")
            second.get_by_label("你的名字").fill("CAS stale draft")
            first.get_by_role("button", name="保存", exact=True).click()
            first.wait_for(state="hidden", timeout=10000)
            assert load_identity()["user_name"] == "CAS winner"

            second.get_by_role("button", name="保存", exact=True).click()
            pages[1].get_by_text("设置已被其他客户端更新或需要恢复", exact=False).first.wait_for(
                state="visible",
                timeout=10000,
            )
            assert second.is_visible()
            assert second.get_by_label("你的名字").input_value() == "CAS stale draft"
            assert load_identity()["user_name"] == "CAS winner"
            for context in contexts:
                context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_source_cards_revision_bound_draft_tests_and_cas(
    tmp_path: Path,
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S09: real settings panes and WS/CAS with fake vendor probes only."""
    import asyncio

    from xsgent.app import sources
    from xsgent.config import load_speech_sources_store, load_web_search_sources_store

    # No vendor connection is made. The RPC handler still performs production
    # confirmation/revision guards before reaching these deterministic probes.
    del isolated_home
    search_calls: list[dict[str, Any]] = []
    speech_modes: list[str] = []
    arrived, release = threading.Event(), threading.Event()

    async def fake_search(draft, *_args, **_kwargs):
        search_calls.append(dict(draft))
        if len(search_calls) == 1:
            arrived.set()
            await asyncio.to_thread(release.wait, 10)
        return sources.SourceTestResult(
            ok=True,
            kind="search",
            mode="query",
            target_host="api.tavily.com",
            billed=True,
            message="fake",
            query="Python",
            title="Synthetic public result",
            domain="example.test",
        )

    async def fake_speech(_draft, *_args, mode="connect", **_kwargs):
        speech_modes.append(mode)
        return sources.SourceTestResult(
            ok=True,
            kind="speech",
            mode=mode,
            target_host="openspeech.bytedance.com",
            billed=mode == "sample",
            message="fake",
        )

    monkeypatch.setattr(sources, "test_search_source", fake_search)
    monkeypatch.setattr(sources, "test_speech_source", fake_speech)
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            contexts = [
                browser.new_context(viewport={"width": 1440, "height": 900}) for _ in range(2)
            ]
            pages = [context.new_page() for context in contexts]
            for page in pages:
                _login_and_wait_hello(page, server.base_url, server.token)
                page.locator('button[data-hint="settings"]').click()
                page.locator("dialog.settings").wait_for(state="visible")
                page.locator("dialog.settings").get_by_role(
                    "button", name="搜索来源", exact=True
                ).click()

            page, _stale_page = pages
            box, stale = [item.locator("dialog.settings") for item in pages]

            def add_tavily(dialog, name, secret):
                panel = dialog.locator('[data-source-kind="searchSources"]')
                panel.get_by_label("公司与协议预设").select_option("tavily-search")
                panel.get_by_role("button", name="添加来源", exact=True).click()
                card = panel.locator("[data-source-id]").last
                card.get_by_label("来源昵称").fill(name)
                card.get_by_label("API Key（仅写入，不回显）").fill(secret)
                return card

            card = add_tavily(box, "Account A", "synthetic-key-A")
            # Confirmation is an explicit user click; cancel sends nothing.
            card.get_by_role("button", name="测试搜索", exact=True).click()
            confirm = page.get_by_role("dialog").filter(has_text="目标：https://api.tavily.com")
            confirm.get_by_text("请求可能产生厂商费用", exact=False).wait_for()
            confirm.get_by_role("button", name="取消", exact=True).click()
            assert search_calls == []

            # Edit a pending test's draft. Its late result must not decorate the new draft.
            card.get_by_role("button", name="测试搜索", exact=True).click()
            page.get_by_role("button", name="确认测试", exact=True).click()
            assert arrived.wait(5), "fake vendor probe was not reached"
            card.get_by_label("来源昵称").fill("Account A edited")
            release.set()
            card.get_by_role("button", name="测试搜索", exact=True).wait_for(state="visible")
            page.wait_for_function(
                "() => !document.querySelector("
                "'[data-source-kind=searchSources] .provider-test').disabled"
            )
            assert card.get_by_text("草稿测试通过", exact=True).count() == 0

            card.get_by_role("button", name="测试搜索", exact=True).click()
            page.get_by_role("button", name="确认测试", exact=True).click()
            card.get_by_text("草稿测试通过", exact=True).wait_for()
            assert search_calls[-1]["name"] == "Account A edited"
            assert search_calls[-1]["apiKey"] == "synthetic-key-A"
            assert not load_web_search_sources_store().get("sources")
            card.get_by_role("button", name="设为默认", exact=True).click()
            box.get_by_label("启用网页搜索", exact=True).check()
            add_tavily(box, "Account B", "synthetic-key-B")

            # Speech and search share the same settings CAS but independent defaults.
            box.get_by_role("button", name="语音来源", exact=True).click()
            panel = box.locator('[data-source-kind="speechSources"]')
            panel.get_by_role("button", name="添加来源", exact=True).click()
            voice = panel.locator("[data-source-id]").last
            voice.get_by_label("来源昵称").fill("Voice A")
            voice.get_by_label("API Key（仅写入，不回显）").fill("synthetic-speech-key")
            voice.get_by_role("button", name="试识别（静音样本）", exact=True).click()
            page.get_by_text("服务端发送固定 80ms 静音 PCM 样音", exact=False).wait_for()
            page.get_by_role("button", name="确认测试", exact=True).click()
            voice.get_by_text("草稿测试通过", exact=True).wait_for()
            assert speech_modes == ["sample"]
            assert not load_speech_sources_store().get("sources")
            voice.get_by_role("button", name="设为默认", exact=True).click()
            box.get_by_label("启用语音听写", exact=True).check()
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)

            search = load_web_search_sources_store()
            speech = load_speech_sources_store()
            assert search["enabled"] and speech["enabled"]
            assert search["sources"][0]["api_key"] == "synthetic-key-A"
            assert search["sources"][1]["api_key"] == "synthetic-key-B"
            assert search["default_source_id"] == search["sources"][0]["id"]
            assert speech["sources"][0]["api_key"] == "synthetic-speech-key"

            # Stale source edits and typed secrets are kept, never re-applied blindly.
            stale_card = add_tavily(stale, "stale draft", "synthetic-stale-key")
            stale.get_by_role("button", name="保存", exact=True).click()
            stale.get_by_text("设置已被其他客户端更新或需要恢复", exact=False).wait_for()
            assert (
                stale_card.get_by_label("API Key（仅写入，不回显）").input_value()
                == "synthetic-stale-key"
            )
            stale.get_by_role("button", name="在最新设置上重新应用我的修改", exact=True).click()
            stale.get_by_text(
                "需要手动审核重叠修改或复合设置：searchSources", exact=False
            ).wait_for()
            assert load_web_search_sources_store() == search

            # Reopen and save a rename with blank key; existing account/key and independent
            # voice source are not overwritten or migrated through the old single form.
            page.locator('button[data-hint="settings"]').click()
            box.wait_for(state="visible")
            box.get_by_role("button", name="搜索来源", exact=True).click()
            saved_card = box.locator('[data-source-kind="searchSources"] [data-source-id]').first
            assert saved_card.get_by_label("API Key（仅写入，不回显）").input_value() == ""
            saved_card.get_by_label("来源昵称").fill("Renamed A")
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            final = load_web_search_sources_store()
            assert final["sources"][0]["name"] == "Renamed A"
            assert final["sources"][0]["api_key"] == "synthetic-key-A"
            assert load_speech_sources_store() == speech

            # Deleting the active account must ask before closing the capability;
            # it may never silently select the second saved account.
            page.locator('button[data-hint="settings"]').click()
            box.wait_for(state="visible")
            box.get_by_role("button", name="搜索来源", exact=True).click()
            first = box.locator('[data-source-kind="searchSources"] [data-source-id]').first
            first.get_by_role("button", name="删除", exact=True).click()
            page.get_by_role("button", name="删除并关闭", exact=True).click()
            remaining = box.locator('[data-source-kind="searchSources"] [data-source-id]')
            playwright_sync.expect(remaining).to_have_count(1)
            remaining.get_by_role("button", name="清除已保存密钥", exact=True).click()
            remaining.get_by_role("button", name="撤销清除", exact=True).wait_for()
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            final = load_web_search_sources_store()
            assert not final["enabled"] and not final["default_source_id"]
            assert final["sources"][0]["id"] == search["sources"][1]["id"]
            assert final["sources"][0]["api_key"] == ""
            assert load_speech_sources_store() == speech
            for context in contexts:
                context.close()
            browser.close()
    finally:
        release.set()
        server.stop()


def test_web_e2e_model_context_profiles_real_cas_and_fake_turn(
    tmp_path: Path, isolated_home: Path
) -> None:
    """C02/C05: browser route draft → real CAS → disk → provider-clamped fake model turn."""
    from xsgent.app.preferences import load_tui_settings
    from xsgent.config import load_settings

    (isolated_home / "config.toml").write_text(
        'model = "e2e-fake-model"\napi_key = "e2e-only"\n'
        'base_url = "http://127.0.0.1:1/v1"\nsuggest_next = false\n'
        '[model_context_profiles."e2e-fake-model"]\nwindow_tokens = 64000\n'
        '[[model_picker]]\nmodel = "e2e-fake-model"\nlabel = "测试模型"\n',
        encoding="utf-8",
    )
    server = LiveWebE2EServer(
        tmp_path, script_fn=lambda *_args: ScriptedStep(chunks=("PROFILE_FAKE_DONE",))
    )
    session = server.store.create(server.root)
    session.set_title("Context profiles E2E")
    other = server.store.create(server.root)
    other.set_title("Context profiles other")
    server.start()
    prefs_path = isolated_home / "tui-settings.json"
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            contexts = [
                browser.new_context(viewport={"width": 1440, "height": 900}) for _ in range(2)
            ]
            pages = [context.new_page() for context in contexts]
            for page in pages:
                _login_and_wait_hello(page, server.base_url, server.token)
                page.evaluate("(sid) => location.hash = sid", session.id)
                page.wait_for_function(
                    "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                    arg=session.id,
                )
                page.locator('button[data-hint="settings"]').click()
                page.locator("dialog.settings").wait_for(state="visible")

            page, stale_page = pages
            del stale_page
            box, stale = [item.locator("dialog.settings") for item in pages]

            def field(dialog, suffix):
                return dialog.locator(f'[data-field="modelContextProfile{suffix}"]')

            assert field(box, "Route").inner_text() == "default/e2e-fake-model"
            assert field(box, "Window").input_value() == "64000"
            field(box, "Window").fill("200000.5")
            box.get_by_role("button", name="保存", exact=True).click()
            box.get_by_text("上下文窗口必须为不少于 4096 的整数", exact=False).wait_for()
            assert not prefs_path.exists()
            field(box, "Window").fill("200000")
            field(box, "RatioMode").select_option("custom")
            field(box, "AutoCompactPct").fill("40")
            assert field(box, "WarningPct").input_value() == "40"
            assert field(box, "OrdinaryEarlyPct").input_value() == "40"
            field(box, "PhaseEarlyPctEnabled").uncheck()
            field(box, "OrdinaryEarlyPctEnabled").uncheck()
            field(box, "KeepRecentPct").fill("12.5")

            # Quickly changing the main model refreshes the controls and keeps
            # each route's unsubmitted edits separate.
            model = box.get_by_label("默认模型", exact=True)
            model.fill("alternate-model")
            assert field(box, "Route").inner_text() == "default/alternate-model"
            assert field(box, "Window").input_value() == ""
            field(box, "Window").fill("90000")
            model.fill("e2e-fake-model")
            assert field(box, "Window").input_value() == "200000"
            assert field(box, "AutoCompactPct").input_value() == "40"
            assert not field(box, "PhaseEarlyPctEnabled").is_checked()
            assert not field(box, "OrdinaryEarlyPctEnabled").is_checked()

            # Non-direct orchestration is explicitly a configured candidate,
            # not an implemented runtime strategy. Save it using the same CAS.
            box.get_by_role("button", name="子代理", exact=True).click()
            box.get_by_text("实际生效：direct。非 direct 仅保存候选", exact=False).wait_for()
            box.locator('[data-field="orchestrationPreset"]').select_option("planner_executor")
            box.get_by_role("button", name="模型与网络", exact=True).click()
            assert field(box, "Window").input_value() == "200000"
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            disk = json.loads(prefs_path.read_text())["model_context_profiles"]
            assert disk["default/alternate-model"]["window_tokens"] == 90000
            assert disk["default/e2e-fake-model"]["window_tokens"] == 200000
            assert disk["default/e2e-fake-model"]["ratios"]["phase_early_pct"] is None
            assert disk["default/e2e-fake-model"]["ratios"]["ordinary_early_pct"] is None

            # The old settings revision loses a CAS conflict, without losing its draft.
            field(stale, "Window").fill("180000")
            stale.get_by_role("button", name="保存", exact=True).click()
            stale.get_by_text("设置已被其他客户端更新或需要恢复", exact=False).wait_for()
            assert field(stale, "Window").input_value() == "180000"
            stale.get_by_role("button", name="在最新设置上重新应用我的修改", exact=True).click()
            stale.get_by_text(
                "需要手动审核重叠修改或复合设置：modelContextProfiles", exact=False
            ).wait_for()
            assert json.loads(prefs_path.read_text())["model_context_profiles"] == disk

            # Reopen from disk, and cancel a new edit without saving.
            page.locator('button[data-hint="settings"]').click()
            box.wait_for(state="visible")
            assert field(box, "Window").input_value() == "200000"
            assert field(box, "AutoCompactPct").input_value() == "40"
            assert not field(box, "PhaseEarlyPctEnabled").is_checked()
            box.get_by_role("button", name="子代理", exact=True).click()
            assert (
                box.locator('[data-field="orchestrationPreset"]').input_value()
                == "planner_executor"
            )
            box.get_by_text("实际生效：direct。非 direct 仅保存候选", exact=False).wait_for()
            box.get_by_role("button", name="模型与网络", exact=True).click()
            field(box, "Window").fill("192000")
            box.get_by_role("button", name="取消", exact=True).click()
            page.get_by_role("button", name="放弃修改", exact=True).click()
            box.wait_for(state="hidden")
            assert json.loads(prefs_path.read_text())["model_context_profiles"] == disk

            # Real Hub/Agent entry point uses the saved profile: fake provider caps
            # at 128K even when the user selected 200K. No actual model calls.
            _send_chat_message(page, "context profile test")
            page.get_by_text("PROFILE_FAKE_DONE", exact=True).wait_for(timeout=10000)
            deadline = time.monotonic() + 5
            while server.running_views() and time.monotonic() < deadline:
                page.wait_for_timeout(30)
            budgets = [
                event
                for event in server.store.read_events(session.id)
                if event.get("type") == "context/budget_resolved"
            ]
            assert budgets[-1]["configured_window"] == 200000
            assert budgets[-1]["effective_window"] == 128000
            assert budgets[-1]["auto_compact_tokens"] == 51200
            assert budgets[-1]["keep_recent_tokens"] == 16000

            # Removing a TOML-backed route is persistent, not silently merged back.
            page.locator('button[data-hint="settings"]').click()
            box.wait_for(state="visible")
            box.get_by_role("button", name="清除本路由画像（继承全局）", exact=True).click()
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            assert "e2e-fake-model" not in load_tui_settings(load_settings()).model_context_profiles
            assert (
                "default/e2e-fake-model"
                not in load_tui_settings(load_settings()).model_context_profiles
            )
            page.locator('button[data-hint="settings"]').click()
            box.wait_for(state="visible")
            assert field(box, "Window").input_value() == ""
            box.get_by_role("button", name="恢复本路由 TOML 基准", exact=True).click()
            assert field(box, "Window").input_value() == "64000"
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            assert (
                load_tui_settings(load_settings())
                .model_context_profiles["e2e-fake-model"]
                .window_tokens
                == 64000
            )
            # The composer shortcut uses the same route CAS and decimal token units.
            page.locator("button.ctx-meter").click()
            quick = page.get_by_role("dialog", name="调整上下文窗口长度")
            quick.wait_for(state="visible")
            quick.get_by_role("button", name="256K", exact=True).click()
            quick.wait_for(state="detached")
            assert (
                load_tui_settings(load_settings())
                .model_context_profiles["default/e2e-fake-model"]
                .window_tokens
                == 256000
            )
            # Hold the reply while the user navigates to a different session.
            # The old popup must neither open nor write a profile on the new session.
            page.evaluate(
                """async () => {
                    const {api} = await import('/static/js/api.js');
                    const original = api.call.bind(api);
                    window.releaseContextReply = null;
                    api.call = async (op, args, opts) => {
                        const reply = await original(op, args, opts);
                        if (op !== 'settings.get') return reply;
                        await new Promise(resolve => {
                            window.releaseContextReply = resolve;
                            document.documentElement.dataset.testContextReply = 'held';
                        });
                        api.call = original;
                        return reply;
                    };
                }"""
            )
            page.locator("button.ctx-meter").click()
            # Locator-based waits avoid Playwright's polling eval under the
            # production CSP. Do not bypass the CSP for this regression.
            page.locator('html[data-test-context-reply="held"]').wait_for(state="attached")
            page.evaluate("(sid) => location.hash = sid", other.id)
            playwright_sync.expect(page.locator(".bc-title")).to_have_text("Context profiles other")
            page.evaluate(
                """async () => {
                    window.releaseContextReply();
                    // Drain the RPC promise and its consumers before asserting.
                    await new Promise(resolve => setTimeout(resolve, 0));
                    delete document.documentElement.dataset.testContextReply;
                }"""
            )
            assert not quick.is_visible()
            for context in contexts:
                context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_version_dialog_is_read_only_until_update_lifecycle_ready(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0046: 真实浏览器版本入口、合成正式发布查询与禁用安装按钮。"""
    from xsgent.app import update

    del isolated_home
    monkeypatch.setenv("XSGENT_MANAGED_ROOT", str(tmp_path / "unmanaged"))
    monkeypatch.setattr(
        update,
        "_latest_release_metadata",
        lambda: {"tag_name": "v99.0.0", "published_at": "2026-12-30"},
    )
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            console_errors, page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            page.locator("button.env-version").click()
            dialog = page.locator("dialog.update-center-dialog")
            dialog.get_by_role("button", name="检查正式版").click()
            dialog.get_by_text("v99.0.0 (v99.0.0)", exact=True).wait_for()
            assert dialog.get_by_text("仅查询发布元数据，尚未验签").is_visible()
            assert dialog.get_by_role("button", name="安装更新并重启").is_disabled()
            assert dialog.get_by_role("button", name="回滚上一版本").count() == 0
            dialog.get_by_role("tab", name=re.compile("预览版")).click()
            assert dialog.get_by_role("button", name="安装预览版并重启").is_disabled()
            dialog.get_by_role("tab", name=re.compile("源码版")).click()
            assert dialog.get_by_text("启用源码开发版部署", exact=True).is_visible()
            assert not dialog.get_by_role("checkbox").is_checked()
            dialog.get_by_role("tab", name=re.compile("稳定版")).click()
            page.keyboard.press("Escape")
            assert not dialog.is_visible()
            assert not (tmp_path / "unmanaged").exists()
            assert console_errors == []
            assert page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()

def test_web_e2e_update_click_polls_real_rpc_progress(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual Chromium UI and Web RPC; synthetic worker response, no external requests."""
    from xsgent.app import update

    del isolated_home
    calls: list[str] = []

    def fake_status(_svc, **_):
        phase = "committed" if calls else "available"
        return {
            "install": {
                "version": "99.0.0" if calls else "0.27.0",
                "installMode": "managed",
                "updateSupported": True,
            },
            "state": phase,
            "stateRevision": 2 if calls else 1,
            "canMutate": True,
            "candidate": {"version": "99.0.0", "tag": "v99.0.0", "verified": True},
            "updateAvailable": not calls,
            "pendingAction": "",
            "hasPrevious": bool(calls),
        }

    def fake_install(svc, **args):
        assert args["target_tag"] == "v99.0.0"
        assert args["expected_revision"] == 1
        calls.append(args["operation_id"])
        result = fake_status(svc)
        result.update(
            state="checking",
            stateRevision=1,
            pendingAction="install",
            install={"version": "0.27.0", "installMode": "managed", "updateSupported": True},
        )
        return result

    monkeypatch.setattr(update.UpdateService, "status", fake_status)
    monkeypatch.setattr(update.UpdateService, "request_install", fake_install)
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            errors, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            page.locator("button.env-version").click()
            dialog = page.locator("dialog.update-center-dialog")
            dialog.get_by_role("button", name="安装更新并重启").click()
            dialog.get_by_text("更新已完成", exact=True).wait_for()
            assert len(calls) == 1
            assert dialog.get_by_role("button", name="回滚上一版本").is_enabled()
            assert errors == [] and page_errors == []
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_e2e_privacy_settings_stats_and_audit_preview(
    tmp_path: Path, isolated_home: Path
) -> None:
    """0047: actual settings CAS, safe WS events, session switch, and audit preview."""
    import asyncio

    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    first = server.store.create(server.root)
    second = server.store.create(server.root)
    first.set_title("Privacy first")
    second.set_title("Privacy second")
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            _, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)

            def open_session(session_id: str) -> None:
                page.evaluate("(sid) => location.hash = sid", session_id)
                page.wait_for_function(
                    "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                    arg=session_id,
                )

            def open_privacy_settings() -> Any:
                page.locator('button[data-hint="settings"]').click()
                box = page.locator("dialog.settings")
                box.wait_for(state="visible")
                box.get_by_role("button", name="隐私与脱敏", exact=True).click()
                return box

            open_session(first.id)
            box = open_privacy_settings()
            enabled = box.get_by_role("checkbox", name="启用模型请求脱敏", exact=False)
            project = box.get_by_role("checkbox", name="自动脱敏 Project 名称", exact=False)
            assert not enabled.is_checked()
            assert not project.is_checked()
            ipv4 = box.get_by_role("checkbox", name="脱敏内网 IPv4", exact=False)
            ipv6 = box.get_by_role("checkbox", name="脱敏内网 IPv6", exact=False)
            assert not ipv4.is_checked() and not ipv6.is_checked()
            enabled.check()
            project.check()
            ipv4.check()
            box.get_by_role("button", name="保存", exact=True).click()
            box.wait_for(state="hidden", timeout=10000)
            box = open_privacy_settings()
            assert box.get_by_role("checkbox", name="启用模型请求脱敏", exact=False).is_checked()
            assert box.get_by_role(
                "checkbox", name="自动脱敏 Project 名称", exact=False
            ).is_checked()
            assert box.get_by_role("checkbox", name="脱敏内网 IPv4", exact=False).is_checked()
            assert not box.get_by_role("checkbox", name="脱敏内网 IPv6", exact=False).is_checked()
            box.get_by_role("button", name="取消", exact=True).click()
            box.wait_for(state="hidden")

            page.locator('button[title="本会话实时隐私代理计数"]').click(timeout=10_000)
            panel = page.locator(".privacy-stats-panel")
            panel.wait_for(state="visible")

            async def publish_events() -> None:
                # Real renderer projection and per-session WS event dispatch.
                view = server.hub.views[first.id]
                event = {
                    "request_id": "req_first",
                    "attempt_id": "attempt_first",
                    "counts": {"project": 2},
                    "total_hits": 2,
                    "project_hits": 2,
                    "processing_ms": 7,
                    "prompt": "do-not-render-canary",
                }
                view.renderer.privacy_event({"type": "privacy/status", "enabled": True})
                view.renderer.privacy_event({"type": "privacy/request_checked", **event})
                view.renderer.privacy_event({"type": "privacy/request_sent", **event})
                view.renderer.privacy_event({"type": "privacy/request_sent", **event})

            assert server._loop is not None
            asyncio.run_coroutine_threadsafe(publish_events(), server._loop).result(timeout=5)
            sent = panel.locator(".privacy-kpi-card").filter(has_text="已发送请求")
            playwright_sync.expect(sent.locator(".privacy-kpi-value")).to_have_text("1")
            assert "do-not-render-canary" not in panel.inner_text()

            open_session(second.id)
            page.locator('button[title="本会话实时隐私代理计数"]').click(timeout=10_000)
            panel.wait_for(state="visible")
            playwright_sync.expect(
                panel.locator(".privacy-kpi-card").filter(has_text="已发送请求").locator(".privacy-kpi-value")
            ).to_have_text("0")
            # Via actual audit panel, not a detached component or a mocked HTTP route.
            page.locator(".privacy-panel").press("Escape")
            page.locator('button[title="会话行为审计与导出"]').click(timeout=10_000)
            audit_panel = page.locator(".audit-panel")
            audit_panel.get_by_role("button", name="导出", exact=True).click()
            export_view = audit_panel.locator(".audit-export-view")
            export_view.get_by_role("button", name="敏感词库与试测", exact=True).click()
            marker = "testcanarypreviewabcdef"
            export_view.get_by_label("试测文本", exact=True).fill(
                f"😀 Authorization: Bearer {marker}\n中文"
            )
            export_view.get_by_role("button", name="试测脱敏规则").click()
            diff = export_view.locator(".redact-preview-root")
            diff.wait_for(state="visible")
            assert marker not in diff.inner_text()
            assert "😀" in diff.inner_text()
            assert not page_errors
            context.close()
            browser.close()
    finally:
        server.stop()


@pytest.mark.parametrize("archived", [False, True])
def test_web_e2e_delete_session_confirmation(
    tmp_path: Path, isolated_home: Path, archived: bool
) -> None:
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    session = server.store.create(server.root)
    session.set_title("确认删除样本")
    session.set_archived(archived)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            _login_and_wait_hello(page, server.base_url, server.token)
            if archived:
                page.get_by_role("button", name="已归档").click()
            row = page.locator(f'[data-session-id="{session.id}"]')
            row.wait_for(state="visible")
            row.hover()
            row.get_by_role("button", name="更多操作").click()
            page.get_by_text("删除会话", exact=True).click()
            page.get_by_text("永久删除会话「确认删除样本」", exact=False).wait_for()
            page.get_by_role("button", name="取消", exact=True).click()
            assert server.store.exists(session.id)
            assert not server.store.is_deleted(session.id)
            row.hover()
            row.get_by_role("button", name="更多操作").click()
            page.get_by_text("删除会话", exact=True).click()
            page.get_by_role("button", name="永久删除").click()
            row.wait_for(state="hidden")
            assert not server.store.exists(session.id)
            page.reload(wait_until="networkidle")
            archive_button = page.get_by_role("button", name="已归档")
            if archived and "active" not in (archive_button.get_attribute("class") or ""):
                archive_button.click()
            row.wait_for(state="hidden")
            context.close()
            browser.close()
    finally:
        server.stop()


def test_web_ui_contract_layout_touch_and_drawer_focus(
    tmp_path: Path, isolated_home: Path
) -> None:
    """A01–A03：实际面板边界、输入按钮命中、模态抽屉键盘隔离。"""
    del isolated_home
    started = threading.Event()
    release = threading.Event()

    def script(_messages: list[dict[str, Any]], _index: int) -> ScriptedStep:
        return ScriptedStep(chunks=("Synthetic running",), on_started=started,
                            wait_before_complete=release)

    server = LiveWebE2EServer(tmp_path, script_fn=script)
    session = server.store.create(server.root)
    session.set_title("Synthetic UI contract")
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            for width, height in [(1440, 900), (1280, 800), (1168, 768), (1100, 768), (1048, 768),
                                  (1024, 768), (901, 768), (900, 768),
                                  (390, 844), (320, 720)]:
                touch = width <= 900
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    has_touch=touch, is_mobile=width <= 640, reduced_motion="reduce",
                )
                page = context.new_page()
                errors, page_errors, _ = _login_and_wait_hello(
                    page, server.base_url, server.token
                )
                prompt = page.locator("textarea.prompt:visible").first
                prompt.fill("中" * 39)
                assert prompt.evaluate("(el) => el.scrollHeight <= el.clientHeight + 1")
                prompt.fill("Synthetic draft")
                page.wait_for_timeout(100)
                result = page.evaluate("""() => {
                    const stage = document.querySelector('#center-stage').getBoundingClientRect();
                    const panel = [...document.querySelectorAll('#left-sidebar,#right-sidebar')]
                      .filter(el => !el.inert).map(el => el.getBoundingClientRect().right);
                    const buttons = [...document.querySelectorAll('.composer-bar button')]
                      .filter(el => !el.hidden && el.getClientRects().length &&
                        getComputedStyle(el).visibility === 'visible');
                    return { center: stage.width, rightmost: Math.max(0,...panel),
                      widths: [...document.querySelectorAll('#left-sidebar,#right-sidebar')]
                        .filter(el => !el.inert).map(el => el.getBoundingClientRect().width),
                      buttons: buttons.map(el => {
                        const r = el.getBoundingClientRect();
                        const hit = document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
                        return {label:el.getAttribute('aria-label')||el.title,
                          w:r.width,h:r.height,inside:r.left >= stage.left-1 &&
                            r.right <= stage.right+1 && r.top>=0 && r.bottom<=innerHeight+1,
                          hit:hit===el||el.contains(hit)};
                      })};
                }""")
                assert result["center"] >= (480 if width > 900 else width - 1), result
                assert result["rightmost"] <= width + 1, result
                if width >= 1048:
                    expected = min(340, (width - 480 - 8) // 2)
                    assert result["widths"] == [expected, expected], result
                elif width > 900:
                    assert len(result["widths"]) == 1, result
                assert result["buttons"], result
                assert all(row["inside"] for row in result["buttons"]), result
                minimum = 44 if touch else 24
                assert all(
                    row["w"] >= minimum - 0.5 and row["h"] >= minimum - 0.5
                    for row in result["buttons"]
                ), result
                assert any(row["label"] == "发送" and row["hit"] for row in result["buttons"])
                config_toggle = page.locator(".composer-mobile-config-btn")
                config = page.locator(".composer-config")
                if touch:
                    playwright_sync.expect(config_toggle).to_be_visible()
                    playwright_sync.expect(config).to_be_hidden()
                    label = config_toggle.inner_text()
                    assert "网络" in label or "严格策略不可用" in label
                    config_toggle.click()
                    playwright_sync.expect(config_toggle).to_have_attribute("aria-expanded", "true")
                    playwright_sync.expect(config.locator(".chip.perm")).to_be_visible()
                    playwright_sync.expect(config.locator(".chip.model")).to_be_focused()
                    page.keyboard.press("Escape")
                    playwright_sync.expect(config).to_be_hidden()
                    playwright_sync.expect(config_toggle).to_be_focused()
                    playwright_sync.expect(config_toggle).to_have_attribute(
                        "aria-expanded", "false"
                    )
                    for button in page.locator(".composer-meta-bar button:visible").all():
                        rect = button.bounding_box()
                        assert rect and rect["width"] >= 44 and rect["height"] >= 44
                else:
                    playwright_sync.expect(config_toggle).to_be_hidden()
                    playwright_sync.expect(config).to_be_visible()
                if width == 1440:
                    def pane_width(side: str, page: Any = page) -> float:
                        return page.locator(f"#{side}-sidebar").evaluate(
                            "(el) => el.getBoundingClientRect().width"
                        )

                    def saved_width(side: str, page: Any = page) -> str | None:
                        return page.evaluate(
                            "(key) => localStorage.getItem(key)", f"xsgent:{side}-width"
                        )

                    for side, key in (("left", "ArrowRight"), ("right", "ArrowLeft")):
                        assert pane_width(side) == 340
                        splitter = page.locator(f"#{side}-splitter")
                        splitter.focus()
                        splitter.press(key)
                        assert pane_width(side) == 360
                        assert saved_width(side) == "360"
                    # 自动缩窄导致压缩/隐藏（包括进入移动抽屉模式），不能清除桌面偏好。
                    for compact in (1100, 901, 390):
                        page.set_viewport_size({"width": compact, "height": 768})
                        page.wait_for_timeout(100)
                        assert saved_width("left") == saved_width("right") == "360"
                        if compact == 1100:
                            assert pane_width("left") == pane_width("right") == 306
                        page.set_viewport_size({"width": 1440, "height": 900})
                        page.wait_for_timeout(100)
                        assert pane_width("left") == pane_width("right") == 360

                    # 主动关开仅复位对应侧栏，不影响另一侧。
                    for side, other, other_width in (
                        ("left", "right", 360), ("right", "left", 340),
                    ):
                        toggle = page.locator(f"#{side}-drawer-toggle")
                        toggle.click()
                        assert saved_width(side) is None
                        toggle.click()
                        playwright_sync.expect(toggle).to_have_attribute("aria-expanded", "true")
                        assert pane_width(side) == 340
                        assert pane_width(other) == other_width
                        assert saved_width(side) is None
                    assert page.locator("#center-stage").evaluate(
                        "(el) => el.getBoundingClientRect().width"
                    ) >= 480
                    overview = page.locator(".welcome-overview-disclosure")
                    assert overview.count() and overview.evaluate("(el) => el.open")
                    playwright_sync.expect(page.locator(".welcome-kpis")).to_be_visible()
                    overview.locator("summary").click()
                    assert not overview.evaluate("(el) => el.open")
                    overview.locator("summary").click()
                    playwright_sync.expect(page.locator(".welcome-kpis")).to_be_visible()
                if width == 390:
                    overview = page.locator(".welcome-overview-disclosure")
                    assert overview.count() and not overview.evaluate("(el) => el.open")
                    left = page.locator("#left-drawer-toggle")
                    left.click()
                    drawer = page.get_by_role("dialog", name="项目与会话")
                    playwright_sync.expect(drawer).to_be_visible()
                    playwright_sync.expect(
                        drawer.get_by_role("button", name="关闭项目与会话")
                    ).to_be_focused()
                    assert page.locator("#center-stage").evaluate("(el) => el.inert")
                    assert page.locator("#topbar").evaluate("(el) => el.inert")
                    for _ in range(30):
                        page.keyboard.press("Tab")
                        assert drawer.evaluate("(el) => el.contains(document.activeElement)")
                    page.keyboard.press("Escape")
                    playwright_sync.expect(left).to_be_focused()
                    playwright_sync.expect(left).to_have_attribute("aria-expanded", "false")
                    assert not page.locator("#center-stage").evaluate("(el) => el.inert")
                    assert prompt.input_value() == "Synthetic draft"
                    # Touch clients intentionally use Enter for newline.
                    page.get_by_role("button", name="发送", exact=True).click()
                    assert started.wait(timeout=8)
                    stop = page.get_by_role("button", name="停止当前回合", exact=True)
                    playwright_sync.expect(stop).to_be_visible()
                    rect = stop.bounding_box()
                    assert rect and rect["width"] >= 44 and rect["height"] >= 44
                    # Running + long draft is the highest-density control state.
                    page.set_viewport_size({"width": 320, "height": 720})
                    long_draft = "\n".join(["Synthetic multiline draft"] * 18)
                    prompt.fill(long_draft)
                    for name in ("放入暂存区", "直接插入当前回合", "冰冻会话", "停止当前回合"):
                        button = page.get_by_role("button", name=name, exact=True)
                        playwright_sync.expect(button).to_be_visible()
                    assert prompt.evaluate(
                        "(el) => el.scrollHeight > el.clientHeight && "
                        "getComputedStyle(el).overflowY === 'auto'"
                    )
                    assert prompt.input_value() == long_draft
                    controls = page.locator(".composer-actions button:visible")
                    for button in controls.all():
                        assert button.evaluate("""el => {
                            const r = el.getBoundingClientRect();
                            const hit = document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
                            return r.width >= 44 && r.height >= 44 && r.left>=0 &&
                              r.right<=innerWidth && r.top>=0 && r.bottom<=innerHeight &&
                              (hit===el || el.contains(hit));
                        }"""), button.get_attribute("aria-label")
                    stop.click()
                    deadline = time.monotonic() + 8
                    while server.running_views() and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    assert not server.running_views()
                assert errors == [] and page_errors == []
                context.close()
            browser.close()
    finally:
        release.set()
        server.stop()


def test_web_mobile_meta_popover_tracks_live_session_and_viewport(
    tmp_path: Path, isolated_home: Path
) -> None:
    """Compact status is one live, accessible projection and never hides desktop controls."""
    del isolated_home
    started = threading.Event()
    release = threading.Event()
    server = LiveWebE2EServer(
        tmp_path,
        script_fn=lambda _messages, _idx: ScriptedStep(
            chunks=("Synthetic status update",), on_started=started,
            wait_before_complete=release,
        ),
    )
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(
                viewport={"width": 390, "height": 844}, reduced_motion="reduce",
            )
            page = context.new_page()
            errors, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            badge = page.locator(".composer-mobile-meta-btn:visible")
            desktop_status = page.locator(".composer-meta-bar")
            popover = page.get_by_role("dialog", name="会话状态与用量", exact=True)
            playwright_sync.expect(badge).to_be_visible()
            playwright_sync.expect(desktop_status).to_be_hidden()
            page.locator("textarea.prompt:visible").fill("Synthetic running status")
            page.get_by_role("button", name="发送", exact=True).click()
            assert started.wait(timeout=8)
            badge.click()
            playwright_sync.expect(popover).to_be_visible()
            playwright_sync.expect(badge).to_have_attribute("aria-expanded", "true")
            playwright_sync.expect(popover.get_by_role("button", name="关闭信息框")).to_be_focused()
            assert popover.evaluate("""el => {
                const r = el.getBoundingClientRect();
                return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight
                  && getComputedStyle(el).animationName === 'none';
            }""")
            for button in popover.get_by_role("button").all():
                rect = button.bounding_box()
                assert rect and rect["width"] >= 44 and rect["height"] >= 44
            elapsed = popover.locator(".mobile-meta-row").filter(
                has_text="主动运行"
            ).locator(".mobile-meta-val")
            initial_elapsed = elapsed.inner_text()
            playwright_sync.expect(elapsed).not_to_have_text(initial_elapsed, timeout=5000)
            usage = popover.locator(".mobile-meta-row").filter(
                has_text="累计用量"
            ).locator(".mobile-meta-val")
            before_usage = usage.inner_text()
            release.set()
            playwright_sync.expect(usage).not_to_have_text(before_usage, timeout=10000)
            page.screenshot(path=str(tmp_path / "mobile-meta-390.png"))
            playwright_sync.expect(popover).to_be_visible()
            page.keyboard.press("Escape")
            playwright_sync.expect(popover).to_have_count(0)
            playwright_sync.expect(badge).to_be_focused()
            badge.click()
            popover.get_by_role("button", name="调整上下文", exact=True).click()
            quick = page.get_by_role("dialog", name="调整上下文窗口长度")
            playwright_sync.expect(quick).to_be_visible()
            playwright_sync.expect(popover).to_have_count(0)
            page.set_viewport_size({"width": 1440, "height": 900})
            playwright_sync.expect(quick).to_have_count(0)
            page.set_viewport_size({"width": 390, "height": 844})
            badge.click()
            playwright_sync.expect(popover).to_be_visible()
            page.set_viewport_size({"width": 720, "height": 440})
            playwright_sync.expect(popover).to_have_count(0)
            playwright_sync.expect(badge).to_be_visible()
            playwright_sync.expect(desktop_status).to_be_hidden()
            badge.click()
            playwright_sync.expect(popover).to_be_visible()
            page.set_viewport_size({"width": 1440, "height": 900})
            playwright_sync.expect(popover).to_have_count(0)
            playwright_sync.expect(badge).to_have_count(0)
            playwright_sync.expect(desktop_status).to_be_visible()
            page.screenshot(path=str(tmp_path / "desktop-meta-1440.png"))
            context.close()

            # A wide coarse-pointer tablet must use the same composer contract.
            touch = browser.new_context(viewport={"width": 900, "height": 720}, has_touch=True)
            page = touch.new_page()
            touch_errors, touch_page_errors, _ = _login_and_wait_hello(
                page, server.base_url, server.token
            )
            playwright_sync.expect(page.locator(".composer-mobile-meta-btn")).to_be_visible()
            playwright_sync.expect(page.locator(".composer-meta-bar")).to_be_hidden()
            playwright_sync.expect(page.locator(".composer-mobile-config-btn")).to_be_visible()
            assert errors == page_errors == touch_errors == touch_page_errors == []
            touch.close()
            browser.close()
    finally:
        release.set()
        server.stop()


def test_web_ui_contract_skin_settings_navigation(
    tmp_path: Path, isolated_home: Path
) -> None:
    """A04/A05/A11：14 个真实皮肤/尺寸组合，设置名称、分组与焦点恢复。"""
    del isolated_home
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            for width, height in [(1440, 900), (390, 844)]:
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    has_touch=width == 390, is_mobile=width == 390,
                    reduced_motion="reduce",
                )
                page = context.new_page()
                errors, page_errors, _ = _login_and_wait_hello(
                    page, server.base_url, server.token
                )
                theme = page.locator('#topbar [data-hint="theme"]')
                for index in range(7):
                    theme.click()
                    options = page.locator(".skin-menu button.skin-option")
                    playwright_sync.expect(options).to_have_count(7)
                    options.nth(index).click()
                    if width == 390:
                        toggle = page.locator(".composer-mobile-config-btn")
                        playwright_sync.expect(toggle).to_be_visible()
                        assert toggle.evaluate("""el => {
                            const r = el.getBoundingClientRect();
                            return r.width>=44 && r.height>=44 && r.left>=0 && r.right<=innerWidth;
                        }""")
                        assert "·" in toggle.inner_text()
                        badge = page.locator(".composer-mobile-meta-btn")
                        badge.click()
                        popover = page.get_by_role("dialog", name="会话状态与用量", exact=True)
                        playwright_sync.expect(popover).to_be_visible()
                        assert popover.evaluate("""el => {
                          const r=el.getBoundingClientRect();
                          return r.left>=0 && r.right<=innerWidth &&
                            r.top>=0 && r.bottom<=innerHeight;
                        }""")
                        page.screenshot(path=str(tmp_path / f"meta-{width}-skin-{index}.png"))
                        page.keyboard.press("Escape")
                        playwright_sync.expect(popover).to_have_count(0)
                        playwright_sync.expect(badge).to_be_focused()
                    page.screenshot(path=str(tmp_path / f"composer-{width}-skin-{index}.png"))
                    settings = page.locator('#topbar [data-hint="settings"]')
                    settings.click()
                    box = page.get_by_role("dialog", name="设置", exact=True)
                    playwright_sync.expect(box).to_be_visible()
                    if width == 390:
                        group = box.get_by_label("设置分类", exact=True)
                        group.select_option("外观与身份")
                        playwright_sync.expect(
                            box.get_by_label("分类内设置", exact=True)
                        ).to_have_value("身份")
                        group.select_option("安全与隐私")
                        sub = box.get_by_label("分类内设置", exact=True)
                        sub.select_option("隐私与脱敏")
                        playwright_sync.expect(
                            box.get_by_text("模型请求隐私代理", exact=True)
                        ).to_be_visible()
                        assert box.evaluate(
                            "(el) => Math.abs(el.getBoundingClientRect().width-innerWidth)<=1"
                        )
                    else:
                        selected = box.get_by_role("button", name="模型与网络", exact=True)
                        playwright_sync.expect(selected).to_have_attribute("aria-current", "page")
                        box.get_by_role("button", name="身份", exact=True).click()
                        playwright_sync.expect(
                            box.get_by_role("button", name="身份", exact=True)
                        ).to_have_attribute("aria-current", "page")
                    box.get_by_role("button", name="取消", exact=True).click()
                    playwright_sync.expect(box).to_have_count(0)
                    playwright_sync.expect(settings).to_be_focused()
                assert errors == [] and page_errors == []
                context.close()
            browser.close()
    finally:
        server.stop()


def test_evaluation_session_entry_fake_run_and_refresh(tmp_path, isolated_home):
    """Project 下方打开评测标签；免费真实 runner、费用提示、刷新后持久状态。"""
    # 使用本机配置中的合成费率验证展示，不实际发送模型请求。
    (isolated_home / "config.toml").write_text(
        '[pricing."e2e-fake-model"]\ninput_per_million=0.15\noutput_per_million=0.6\n',
        encoding="utf-8",
    )
    server = LiveWebE2EServer(tmp_path)
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            _, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            entry = page.get_by_role("button", name="评测", exact=True)
            assert entry.evaluate(
                "el => el.closest('.side-evaluation').previousElementSibling"
                ".classList.contains('side-projects')"
            )
            entry.click()
            panel = page.locator(".evaluation-panel")
            panel.wait_for(state="visible")
            panel.get_by_label("评测模式").select_option("live")
            assert panel.get_by_text(
                "真实评测会消耗模型 API 余额或 Coding Plan 额度", exact=False
            ).is_visible()
            assert panel.get_by_text("实际消耗可能超出预算", exact=False).is_visible()
            assert panel.get_by_text("≈ 12M", exact=True).is_visible()
            attempt = panel.get_by_label("单次预算（USD）")
            attempt.fill("8")
            assert panel.get_by_role("button", name="开始真实试点").is_disabled()
            assert panel.get_by_text("单次预算不能高于试点预算").is_visible()
            attempt.fill("0.5")
            assert panel.get_by_role("button", name="开始真实试点").is_enabled()
            page.screenshot(path=str(tmp_path / "evaluation-desktop.png"))
            panel.get_by_role("button", name="开始真实试点").click()
            page.get_by_role("button", name="取消", exact=True).click()
            assert page.locator(".eval-run").count() == 0
            panel.get_by_label("评测模式").select_option("fake")
            panel.get_by_label("评测题库").select_option("triage")
            assert panel.get_by_text("对照只读子代理", exact=False).is_visible()
            panel.get_by_role("button", name="开始免费评测").click()
            panel.get_by_text("已结算 60 / 60", exact=True).wait_for(timeout=30_000)
            assert panel.get_by_text("实际 API 消耗 $0", exact=False).is_visible()
            panel.locator('.eval-status-badge[data-tone="ok"]').get_by_text("已完成").wait_for()
            assert panel.get_by_text("不代表模型能力", exact=False).is_visible()
            playwright_sync.expect(panel.locator(".eval-meta")).to_contain_text("日志与系统排障")
            page.reload(wait_until="networkidle")
            page.get_by_role("button", name="评测", exact=True).click()
            panel.get_by_text("已结算 60 / 60", exact=True).wait_for(timeout=10_000)
            with page.expect_download() as download:
                panel.get_by_role("link", name="导出", exact=False).click()
            report = tmp_path / "evaluation-export.json"
            download.value.save_as(str(report))
            exported = json.loads(report.read_text(encoding="utf-8"))
            assert exported["job"]["completed"] == 60
            assert exported["job"]["mode"] == "fake"
            assert exported["job"]["known_cost_usd"] is None
            assert "provider_snapshot" not in exported
            assert panel.locator(".eval-tag-version").is_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#left-sidebar").wait_for(state="hidden", timeout=5000)
            page.locator("#right-sidebar").wait_for(state="hidden", timeout=5000)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert panel.get_by_label("评测模式").is_visible()
            assert not panel.evaluate("el => el.closest('#center-stage').inert")
            page.screenshot(path=str(tmp_path / "evaluation-mobile.png"))
            page.set_viewport_size({"width": 320, "height": 694})
            panel.get_by_label("评测模式").select_option("live")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            panel.get_by_role("button", name="删除", exact=True).click()
            page.get_by_role("button", name="取消", exact=True).click()
            assert panel.locator(".eval-run").count() == 1
            panel.get_by_role("button", name="删除", exact=True).click()
            page.get_by_role("button", name="确认删除", exact=True).click()
            panel.get_by_text("暂无评测记录。").wait_for(timeout=10_000)
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.stop()
