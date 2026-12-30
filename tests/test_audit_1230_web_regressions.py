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


@pytest.mark.parametrize(
    ("code", "hint"),
    [
        ("MAX_SESSIONS_EXCEEDED", "会话数预算"),
        ("MAX_READ_BYTES_EXCEEDED", "读取预算"),
        ("MAX_ZIP_BYTES_EXCEEDED", "输出大小预算"),
        ("DEADLINE_EXCEEDED", "处理时间预算"),
        ("LIMIT_EXCEEDED", "导出资源或日志结构异常"),
    ],
)
async def test_export_limit_has_specific_safe_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, hint: str
) -> None:
    from xsgent.app.audit import scoped_export

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))

    def fail(*args, **kwargs):
        raise scoped_export.ExportLimitError("synthetic private canary", code=code)

    monkeypatch.setattr(scoped_export, "preview_export_selection", fail)
    async with _client(SessionStore(tmp_path / "sessions"), tmp_path) as client:
        await _login(client)
        response = await client.post("/api/audit/export/preview", json={})
        assert response.status_code == 413
        assert response.json()["code"] == code
        assert hint in response.json()["error"]
        assert "canary" not in response.text


async def test_large_frozen_all_selection_progress_and_streamed_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import io

    from xsgent.app.audit import scoped_export

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    # A synthetic large selection crosses the old 200-session ceiling.
    # Lower the former per-session byte ceiling to prove valid records are no
    # longer omitted on default exports.
    monkeypatch.setattr(scoped_export, "MAX_SESSION_READ_BYTES", 128)
    store = SessionStore(tmp_path / "sessions")
    for index in range(205):
        _seed(store, tmp_path, f"synthetic record {index}")
    real_build = scoped_export.build_scoped_export_bundle
    reached, release = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        callback = kwargs["progress"]
        assert callback is not None

        def progress(phase, processed, total):
            callback(phase, processed, total)
            if phase == "redacting" and processed == 1 and not reached.is_set():
                reached.set()
                if not release.wait(15):
                    raise RuntimeError("synthetic progress barrier timeout")

        kwargs["progress"] = progress
        return real_build(*args, **kwargs)

    monkeypatch.setattr(scoped_export, "build_scoped_export_bundle", blocked)

    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        assert preview.status_code == 200, preview.text
        candidates = preview.json()
        assert len(candidates["sessions"]) == 205
        assert not candidates["truncated"]
        assert candidates["skipped_count"] == 0
        # Select-all binds the frozen preview, not subsequent sessions.
        _seed(store, tmp_path, "late synthetic session")
        progress_id = "a" * 32
        task = asyncio.create_task(
            client.post(
                "/api/audit/export/dry-run",
                json={
                    "previewId": candidates["previewId"],
                    "select_all": True,
                    "text_select_all": True,
                    "content_mode": "full_text",
                    "include_sections": ["model"],
                    "progressId": progress_id,
                },
            )
        )
        try:
            assert await asyncio.to_thread(reached.wait, 10)
            observed = await client.post(
                "/api/audit/export/progress", json={"progressId": progress_id}
            )
            assert observed.json() == {
                "progressId": progress_id,
                "phase": "redacting",
                "processed": 1,
                "total": 205,
            }
            unrelated = await client.post(
                "/api/audit/export/progress", json={"progressId": "b" * 32}
            )
            assert unrelated.status_code == 404
        finally:
            release.set()
        dry = await task
        assert dry.status_code == 200, dry.text
        assert dry.json()["session_count"] == 205
        expired = await client.post("/api/audit/export/progress", json={"progressId": progress_id})
        assert expired.status_code == 404
        assert (
            await client.post(
                "/api/audit/export/bundle",
                json={
                    "planId": dry.json()["planId"],
                    "confirmText": False,
                },
            )
        ).status_code == 400
        downloaded = await client.post(
            "/api/audit/export/bundle",
            json={
                "planId": dry.json()["planId"],
                "confirmText": True,
            },
        )
        assert downloaded.status_code == 200
        with zipfile.ZipFile(io.BytesIO(downloaded.content)) as package:
            import json

            manifest = json.loads(package.read("manifest.json"))
            assert manifest["scope"]["session_count"] == 205
            assert all(row["text_projection"] for row in manifest["sessions"])
            for member, digest in manifest["sha256"].items():
                assert hashlib.sha256(package.read(member)).hexdigest() == digest
            assert len(manifest["sha256"]) == len(package.namelist()) - 1
            assert not any(
                b"late synthetic session" in package.read(name) for name in package.namelist()
            )


async def _wait_export_terminal(client: httpx.AsyncClient, progress_id: str) -> dict:
    async with asyncio.timeout(15):
        while True:
            response = await client.post(
                "/api/audit/export/progress", json={"progressId": progress_id}
            )
            assert response.status_code == 200, response.text
            doc = response.json()
            if doc.get("state") in ("ready", "failed", "cancelled"):
                return doc
            await asyncio.sleep(0.015)


async def test_background_archive_reconnect_restart_repeat_download_explicit_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app.audit import scoped_export, temp_lease

    root = tmp_path / "leases"
    monkeypatch.setattr(temp_lease, "audit_temp_root", lambda: root)
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "synthetic archive")
    real_build = scoped_export.build_scoped_export_bundle
    started, released = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        callback = kwargs["progress"]

        def progress(phase, processed, total):
            callback(phase, processed, total)
            if phase == "packaging" and processed == 0:
                started.set()
                if not released.wait(15):
                    raise RuntimeError("synthetic packaging barrier timeout")

        kwargs["progress"] = progress
        return real_build(*args, **kwargs)

    monkeypatch.setattr(scoped_export, "build_scoped_export_bundle", blocked)
    progress_id = "c" * 32
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = (await client.post("/api/audit/export/preview", json={})).json()
        # The POST returns before compression completes.
        accepted = await client.post(
            "/api/audit/export/job",
            json={
                "previewId": preview["previewId"],
                "session_ids": [sid],
                "text_session_ids": [sid],
                "content_mode": "full_text",
                "progressId": progress_id,
            },
        )
        assert accepted.status_code == 202
        try:
            assert await asyncio.to_thread(started.wait, 10)
            progress = (
                await client.post("/api/audit/export/progress", json={"progressId": progress_id})
            ).json()
            assert progress["phase"] == "packaging"
            assert progress["processed"] == 0 and progress["total"] > 1
            assert (await client.post("/api/audit/export/archives", json={})).json()[
                "archives"
            ] == []
            assert (
                await client.post(
                    "/api/audit/export/archive/download",
                    json={
                        "archiveId": progress_id,
                        "confirmText": True,
                    },
                )
            ).status_code == 404
        finally:
            released.set()
        finished = await _wait_export_terminal(client, progress_id)
        assert finished["state"] == "ready", finished
        assert finished["result"]["archiveId"] == progress_id
        assert not list(root.glob("export-*"))
    # New application instance has no in-memory job or plan. Durable archive
    # recovers the same receipt; repeat downloads differ from one-shot legacy plans.
    async with _client(store, tmp_path) as restarted:
        await _login(restarted)
        recovered = (
            await restarted.post("/api/audit/export/progress", json={"progressId": progress_id})
        ).json()
        assert recovered["state"] == "ready"
        history = (await restarted.post("/api/audit/export/archives", json={})).json()
        assert [row["archiveId"] for row in history["archives"]] == [progress_id]
        assert (
            await restarted.post(
                "/api/audit/export/archive/download",
                json={
                    "archiveId": progress_id,
                },
            )
        ).status_code == 400
        args = {"archiveId": progress_id, "confirmText": True}
        first = await restarted.post("/api/audit/export/archive/download", json=args)
        second = await restarted.post("/api/audit/export/archive/download", json=args)
        assert first.status_code == second.status_code == 200
        assert first.content == second.content
        assert (
            await restarted.post(
                "/api/audit/export/archive/delete",
                json={
                    "archiveId": progress_id,
                },
            )
        ).status_code == 400
        assert (
            await restarted.post(
                "/api/audit/export/archive/delete",
                json={
                    "archiveId": progress_id,
                    "confirmDelete": True,
                },
            )
        ).status_code == 200
        assert (await restarted.post("/api/audit/export/archives", json={})).json()[
            "archives"
        ] == []
        assert (
            await restarted.post(
                "/api/audit/export/progress",
                json={
                    "progressId": progress_id,
                },
            )
        ).status_code == 404
        assert store.exists(sid)


async def test_background_cancel_cleans_staged_files_and_releases_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app.audit import scoped_export, temp_lease

    root = tmp_path / "leases"
    monkeypatch.setattr(temp_lease, "audit_temp_root", lambda: root)
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "synthetic cancelled archive")
    real_build = scoped_export.build_scoped_export_bundle
    started, released = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        callback = kwargs["progress"]

        def progress(phase, processed, total):
            callback(phase, processed, total)
            if phase == "packaging" and processed == 0:
                started.set()
                if not released.wait(15):
                    raise RuntimeError("synthetic packaging barrier timeout")

        kwargs["progress"] = progress
        return real_build(*args, **kwargs)

    monkeypatch.setattr(scoped_export, "build_scoped_export_bundle", blocked)
    progress_id = "d" * 32
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = (await client.post("/api/audit/export/preview", json={})).json()
        accepted = await client.post(
            "/api/audit/export/job",
            json={
                "previewId": preview["previewId"],
                "session_ids": [sid],
                "progressId": progress_id,
            },
        )
        assert accepted.status_code == 202
        try:
            assert await asyncio.to_thread(started.wait, 10)
            assert list(root.glob("export-*"))
            assert (
                await client.post(
                    "/api/audit/export/cancel",
                    json={
                        "progressId": progress_id,
                    },
                )
            ).status_code == 200
            # The worker still owns the temporary lease until it has stopped.
            assert (await client.post("/api/audit/export/preview", json={})).status_code == 429
        finally:
            released.set()
        finished = await _wait_export_terminal(client, progress_id)
        assert finished["state"] == "cancelled", finished
        assert not list(root.glob("export-*"))
        assert (await client.post("/api/audit/export/archives", json={})).json()["archives"] == []
        assert (await client.post("/api/audit/export/preview", json={})).status_code == 200


async def test_background_disk_failure_does_not_publish_partial_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from xsgent.app.audit import scoped_export, temp_lease

    root = tmp_path / "leases"
    monkeypatch.setattr(temp_lease, "audit_temp_root", lambda: root)
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "synthetic storage failure")

    def fail(*args, **kwargs):
        kwargs["out_path"].write_bytes(b"synthetic incomplete file")
        raise OSError(errno.ENOSPC, "synthetic private path")

    monkeypatch.setattr(scoped_export, "build_scoped_export_bundle", fail)
    progress_id = "e" * 32
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = (await client.post("/api/audit/export/preview", json={})).json()
        accepted = await client.post(
            "/api/audit/export/job",
            json={
                "previewId": preview["previewId"],
                "session_ids": [sid],
                "progressId": progress_id,
            },
        )
        assert accepted.status_code == 202
        terminal = await _wait_export_terminal(client, progress_id)
        assert terminal["state"] == "failed"
        assert terminal["error"] == "存储空间不足，导出未完成"
        assert not list(root.glob("export-*"))
        assert (await client.post("/api/audit/export/archives", json={})).json()["archives"] == []
