"""Real Chromium through the audit panel to a safe downloaded ZIP (0044)."""

from __future__ import annotations

import json
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _web_e2e_support import LiveWebE2EServer
from test_web_e2e_playwright import _launch_browser, _login_and_wait_hello, playwright_sync


def test_web_audit_export_preflight_and_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app.audit import scoped_export

    real_build = scoped_export.build_scoped_export_bundle
    reached, release = threading.Event(), threading.Event()

    def gated(*args, **kwargs):
        callback = kwargs["progress"]

        def progress(phase, processed, total):
            callback(phase, processed, total)
            if phase == "redacting" and processed == 0 and not reached.is_set():
                reached.set()
                if not release.wait(30):
                    raise RuntimeError("synthetic browser progress barrier timeout")

        kwargs["progress"] = progress
        return real_build(*args, **kwargs)

    monkeypatch.setattr(scoped_export, "build_scoped_export_bundle", gated)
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
            panel = page.locator(".audit-panel")
            panel.wait_for(state="visible")
            # Verify no horizontal overflow in the audit panel body
            overflow = panel.evaluate(
                "el => { const s = el.querySelector('.audit-scroll'); "
                "return s ? s.scrollWidth - s.clientWidth : 0; }"
            )
            assert overflow <= 2, f"audit-scroll overflowed horizontally by {overflow}px"
            panel.get_by_role("button", name="导出", exact=True).click()
            export_view = panel.locator(".audit-export-view")
            export_view.wait_for(state="visible")
            # Sessions auto-load on opening Export; workspace/model dropdowns populate.
            choose = export_view.get_by_role("checkbox", name="Synthetic audit selection")
            choose.wait_for(state="visible", timeout=10_000)
            assert not choose.is_checked()
            # Ensure null statusBanner never leaks literal "null" text into the DOM.
            null_text_nodes = export_view.evaluate(
                "el => Array.from(el.childNodes)"
                ".filter(n => n.nodeType === 3 && n.textContent.trim() === 'null').length"
            )
            assert null_text_nodes == 0
            export_overflow = panel.evaluate(
                "el => { const s = el.querySelector('.audit-scroll'); "
                "return s ? s.scrollWidth - s.clientWidth : 0; }"
            )
            assert export_overflow <= 2
            ws_options = (
                export_view.get_by_label("工作区", exact=True).locator("option").all_inner_texts()
            )
            assert len(ws_options) >= 2
            model_options = (
                export_view.get_by_label("模型", exact=True).locator("option").all_inner_texts()
            )
            assert any("synthetic" in opt for opt in model_options)
            choose.check()
            full_text = export_view.get_by_role("checkbox", name="包含脱敏对话正文", exact=False)
            full_text.check()
            assert not export_view.get_by_role("checkbox", name="包含本会话脱敏正文").is_checked()
            assert export_view.get_by_role("button", name="开始脱敏").is_disabled()
            export_view.get_by_role("button", name="全选已选正文", exact=True).click()
            assert export_view.get_by_role("checkbox", name="包含本会话脱敏正文").is_checked()
            assert export_view.get_by_role("button", name="开始脱敏").is_enabled()
            export_view.get_by_role("button", name="取消正文勾选", exact=True).click()
            assert not export_view.get_by_role("checkbox", name="包含本会话脱敏正文").is_checked()
            assert export_view.get_by_role("button", name="开始脱敏").is_disabled()
            full_text.uncheck()
            cost = export_view.get_by_role("checkbox", name="包含已知费用估算", exact=False)
            assert not cost.is_checked()
            trace = export_view.get_by_role("checkbox", name="执行时间轴", exact=False)
            assert not trace.is_checked()
            export_view.get_by_role("button", name="开始脱敏").click()
            try:
                footer = export_view.locator(".audit-export-footer")
                playwright_sync.expect(
                    footer.get_by_text("脱敏中 · 已完成 0/1 个会话（第 1 个处理中）", exact=True)
                ).to_be_visible(timeout=10_000)
                bar = footer.get_by_role("progressbar", name="导出进度")
                playwright_sync.expect(bar).to_have_attribute("value", "0")
                assert footer.get_by_role("button", name="脱敏中…").is_disabled()
                # Reopen the application in the same browser context while the
                # original job is still gated: local capability reconnects.
                resumed = context.new_page()
                resumed.on("pageerror", lambda exc: page_errors.append(str(exc)))
                resumed.goto(server.base_url, wait_until="networkidle")
                resumed_panel = resumed.locator(".audit-panel")
                if not resumed_panel.is_visible():
                    resumed.locator('button[title="会话行为审计与导出"]').click(timeout=15_000)
                resumed_panel.wait_for(state="visible")
                if not resumed_panel.locator(".audit-export-view").is_visible():
                    resumed_panel.get_by_role("button", name="导出", exact=True).click()
                resumed_footer = resumed.locator(".audit-export-footer")
                playwright_sync.expect(
                    resumed_footer.get_by_text(
                        "脱敏中 · 已完成 0/1 个会话（第 1 个处理中）",
                        exact=True,
                    )
                ).to_be_visible(timeout=10_000)
            finally:
                release.set()
            playwright_sync.expect(
                resumed_footer.get_by_role("button", name="下载 ZIP")
            ).to_be_enabled(timeout=15_000)
            resumed.close()
            confirm = export_view.get_by_role("button", name="下载 ZIP")
            playwright_sync.expect(confirm).to_be_enabled(timeout=10_000)
            with page.expect_download() as download:
                confirm.click()
            result = tmp_path / "browser-audit.zip"
            download.value.save_as(result)
            with zipfile.ZipFile(result) as package:
                manifest = json.loads(package.read("manifest.json"))
                assert manifest["scope"]["session_count"] == 1
                assert manifest["content_mode"] == "stats_only"
                summary = json.loads(package.read("summary/audit-multi.json"))
                assert summary["coverage"]["cost"] == "omitted"
                assert "cost" not in summary
                assert "summary/rsi.json" in package.namelist()
                assert "summary/choices.json" in package.namelist()
                assert "summary/traces.json" in package.namelist()
                assert "traces/execution_trace.chrome.json" not in package.namelist()
                for name in package.namelist():
                    assert session.id not in name
                    assert b"E2E-AUDIT-PRIVATE-CANARY" not in package.read(name)
                    assert not name.endswith(("/events.jsonl", "/transcript.md"))
            cost.check()
            trace.check()
            # Change content modules after preview: discovery stays valid, and
            # deselected model/choice artifacts are absent even with cost enabled.
            export_view.get_by_role("checkbox", name="用户指纹", exact=False).uncheck()
            export_view.get_by_role("checkbox", name="模型审计", exact=False).uncheck()
            export_view.get_by_role("button", name="开始脱敏").click()
            playwright_sync.expect(confirm).to_be_enabled(timeout=10_000)
            with page.expect_download() as priced_download:
                confirm.click()
            cost_path = tmp_path / "browser-audit-cost.zip"
            priced_download.value.save_as(cost_path)
            with zipfile.ZipFile(cost_path) as package:
                summary = json.loads(package.read("summary/audit-multi.json"))
                assert "cost" in summary
                assert summary["cost"]["known_cost_usd"] is None
                assert summary["coverage"]["cost"] != "omitted"
                assert summary["coverage"]["choices"] == "omitted"
                assert summary["coverage"]["model"] == "omitted"
                assert "usage" not in summary and "sessions" not in summary
                assert not any(name.endswith("/metrics.json") for name in package.namelist())
                assert "summary/choices.json" not in package.namelist()
                assert "summary/traces.json" in package.namelist()
                assert "traces/execution_trace.chrome.json" in package.namelist()
                assert b"E2E-AUDIT-PRIVATE-CANARY" not in package.read(
                    "traces/execution_trace.chrome.json"
                )
            # A safe HTTP error belongs beside the actions, not above the
            # lengthy list. No real export data or error text is injected.
            page.route(
                "**/api/audit/export/job",
                lambda route: route.fulfill(
                    status=413,
                    json={"error": "合成导出失败提示", "code": "LIMIT_EXCEEDED"},
                ),
            )
            export_view.get_by_role("button", name="开始脱敏").click()
            playwright_sync.expect(
                footer.get_by_text("合成导出失败提示", exact=True)
            ).to_be_visible(timeout=10_000)
            page.unroute("**/api/audit/export/job")
            export_view.get_by_role("button", name="导出记录", exact=True).click()
            records = export_view.get_by_role("button", name="下载档案")
            playwright_sync.expect(records).to_have_count(2, timeout=10_000)
            records.first.click()
            confirm = page.get_by_role("dialog", name="下载导出档案")
            confirm.get_by_role("button", name="取消", exact=True).click()
            playwright_sync.expect(records).to_have_count(2)
            records.first.click()
            with page.expect_download() as repeated:
                confirm.get_by_role("button", name="确认下载", exact=True).click()
            assert repeated.value.suggested_filename == "xsgent-audit.zip"
            playwright_sync.expect(records).to_have_count(2)
            export_view.get_by_role("button", name="删除档案").first.click()
            confirm_delete = page.get_by_role("dialog", name="删除导出档案")
            confirm_delete.get_by_role("button", name="取消", exact=True).click()
            playwright_sync.expect(records).to_have_count(2)
            export_view.get_by_role("button", name="删除档案").first.click()
            confirm_delete.get_by_role("button", name="确认删除", exact=True).click()
            playwright_sync.expect(records).to_have_count(1, timeout=10_000)
            assert server.store.exists(session.id)
            assert not page_errors
            context.close()
            browser.close()
    finally:
        release.set()
        server.stop()
