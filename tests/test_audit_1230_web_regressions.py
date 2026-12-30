"""Synthetic 1230 export regressions; no real session text, IDs or credentials."""

from __future__ import annotations

import asyncio
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.audit import redact
from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_export_bundle
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app, create_pairing_ticket


def _seed(store: SessionStore, workspace: Path, text: str) -> str:
    sess = store.create(workspace)
    store.append_event(
        sess.id,
        {
            "type": "message",
            "at": datetime.now(UTC).isoformat(),
            "message": {"role": "user", "content": text},
        },
    )
    return sess.id


def _client(store: SessionStore, workspace: Path) -> httpx.AsyncClient:
    token = "synthetic-route-test"
    hub = Hub(
        settings=Settings(api_key=SecretStr("synthetic"), model="synthetic"),
        root=workspace,
        store=store,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(hub, token), raise_app_exceptions=False),
        base_url="http://testserver",
        follow_redirects=True,
        headers={"Origin": "http://testserver"},
    )


async def _login(client: httpx.AsyncClient) -> None:
    ticket = create_pairing_ticket("synthetic-route-test")
    assert (await client.get(f"/?ticket={ticket}")).status_code == 200


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="待修：预审包到期回调与下载规则复检交错，HTTP 500 后 export_busy 无法恢复",
)
async def test_zip_plan_expiry_during_rule_recheck_does_not_poison_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "synthetic message")
    original_loader = redact.load_redact_rules_config
    entered, release = threading.Event(), threading.Event()
    block = False

    def blocked_loader(*args, **kwargs):
        if block:
            entered.set()
            if not release.wait(8):
                raise RuntimeError("synthetic rule loader barrier not released")
        return original_loader(*args, **kwargs)

    # make_audit_routes captures this dependency when create_app executes.
    monkeypatch.setattr(redact, "load_redact_rules_config", blocked_loader)
    loop = asyncio.get_running_loop()
    original_call_later = loop.call_later
    expiry_callbacks = []

    def capture_expiry(delay, callback, *args, **kwargs):
        if getattr(callback, "__name__", "") == "_expire_plan":
            expiry_callbacks.append((callback, args))
        return original_call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", capture_expiry)
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        assert preview.status_code == 200, preview.text
        dry = await client.post(
            "/api/audit/export/dry-run",
            json={"previewId": preview.json()["previewId"], "session_ids": [sid]},
        )
        assert dry.status_code == 200, dry.text
        assert expiry_callbacks
        block = True
        task = asyncio.create_task(
            client.post("/api/audit/export/bundle", json={"planId": dry.json()["planId"]})
        )
        try:
            if not await asyncio.to_thread(entered.wait, 5):
                raise RuntimeError("rule loader barrier was not reached")
            callback, args = expiry_callbacks[-1]
            callback(*args)
        finally:
            release.set()
        result = await task
        block = False
        next_preview = await client.post("/api/audit/export/preview", json={})
        # Either consume the pre-expiry claim or explicitly reject an expired plan;
        # no invalid state and no persistent export_busy.
        assert (result.status_code, next_preview.status_code) in ((200, 200), (409, 200))


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="待修：Web full_text 未提供 text_session_ids 时默认把所有已选会话加入全文",
)
async def test_web_full_text_requires_explicit_text_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    first = _seed(store, tmp_path, "synthetic first")
    second = _seed(store, tmp_path, "synthetic second")
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        assert preview.status_code == 200, preview.text
        scope = {"previewId": preview.json()["previewId"], "session_ids": [first, second]}
        # Missing explicit text authorization must not silently mean "all selected text".
        dry = await client.post(
            "/api/audit/export/dry-run",
            json={**scope, "content_mode": "full_text"},
        )
        assert dry.status_code == 400, dry.status_code


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="待修：严格导出的内置规则强制开启，但独立项目标题总开关可绕过",
)
def test_strict_zip_masks_bare_project_title_even_if_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    project = tmp_path / "OrchidExampleCanary"
    project.mkdir()
    sid = _seed(store, project, "Investigate OrchidExampleCanary please.")
    result = build_scoped_export_bundle(
        store,
        ExportSelection(
            session_ids=[sid],
            text_session_ids=[sid],
            content_mode="full_text",
            redact_profile="strict",
        ),
        rules_config=redact.RedactRulesConfig(mask_project_titles=False),
        out_path=tmp_path / "export.zip",
    )
    assert result.output_path is not None
    with zipfile.ZipFile(result.output_path) as archive:
        assert not any(b"OrchidExampleCanary" in archive.read(name) for name in archive.namelist())
