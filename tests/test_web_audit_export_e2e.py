"""Real Chromium through the audit panel to a safe downloaded ZIP (0044)."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from _web_e2e_support import LiveWebE2EServer
from test_web_e2e_playwright import _launch_browser, _login_and_wait_hello, playwright_sync


def test_web_audit_export_preflight_and_download(tmp_path: Path) -> None:
    server = LiveWebE2EServer(tmp_path)
    session = server.store.create(server.root)
    session.set_title("Synthetic audit selection")
    now = datetime.now(UTC).isoformat()
    server.store.append_event(
        session.id,
        {
            "type": "message",
            "at": now,
            "message": {"role": "user", "content": "E2E-AUDIT-PRIVATE-CANARY"},
        },
    )
    server.store.append_event(
        session.id,
        {
            "type": "llm/call",
            "at": now,
            "model": "synthetic",
            "usage": {"prompt_tokens": 7},
            "status": "ok",
        },
    )
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            _, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            page.locator('button[title="会话行为审计与导出"]').click(timeout=10_000)
            page.get_by_role("button", name="作用域导出").click()
            dialog = page.get_by_role("dialog", name="作用域审计导出")
            dialog.get_by_role("button", name="筛选会话").click()
            choose = dialog.get_by_role("checkbox", name="Synthetic audit selection")
            choose.wait_for(state="visible")
            assert not choose.is_checked()
            choose.check()
            dialog.get_by_role("button", name="运行脱敏预审").click()
            confirm = dialog.get_by_role("button", name="确认下载 ZIP")
            playwright_sync.expect(confirm).to_be_enabled(timeout=10_000)
            with page.expect_download() as download:
                confirm.click()
            result = tmp_path / "browser-audit.zip"
            download.value.save_as(result)
            with zipfile.ZipFile(result) as package:
                manifest = json.loads(package.read("manifest.json"))
                assert manifest["scope"]["session_count"] == 1
                assert manifest["content_mode"] == "stats_only"
                for name in package.namelist():
                    assert session.id not in name
                    assert b"E2E-AUDIT-PRIVATE-CANARY" not in package.read(name)
                    assert not name.endswith(("/events.jsonl", "/transcript.md"))
            assert not page_errors
            context.close()
            browser.close()
    finally:
        server.stop()
