"""Actual HTTP preview/plan download, opaque handles and no raw archive bypass."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app, create_pairing_ticket


def test_http_export_plan_is_bound_and_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(tmp_path)
    at = datetime.now(UTC).isoformat()
    store.append_event(
        sess.id,
        {"type": "message", "at": at, "message": {"role": "user", "content": "PRIVATE-CANARY"}},
    )
    store.append_event(
        sess.id,
        {
            "type": "llm/call",
            "at": at,
            "status": "ok",
            "model": "synthetic",
            "usage": {"prompt_tokens": 5},
        },
    )
    hub = Hub(
        settings=Settings(api_key=SecretStr("fake"), model="fake"), root=tmp_path, store=store
    )
    token = "test-token"
    app = create_app(hub, token)
    with TestClient(app, headers={"Origin": "http://testserver"}) as client:
        assert client.get(f"/?ticket={create_pairing_ticket(token)}").status_code == 200

        def post(suffix: str, payload: dict):
            return client.post("/api/audit/export/" + suffix, json=payload)

        preview = post("preview", {}).json()
        assert "selection_fingerprint" not in preview
        assert all("file_fingerprint" not in row for row in preview["sessions"])
        scope = {"previewId": preview["previewId"], "session_ids": [sess.id]}
        assert post("bundle", scope).status_code == 409
        assert post("dry-run", {**scope, "workspaces": ["other"]}).status_code == 409

        # Mutation after first preview invalidates it.
        store.append_event(
            sess.id,
            {"type": "message", "at": at, "message": {"role": "user", "content": "SECOND-CANARY"}},
        )
        assert post("dry-run", scope).status_code == 409
        preview = post("preview", {}).json()
        scope["previewId"] = preview["previewId"]
        dry = post("dry-run", scope)
        assert dry.status_code == 200, dry.text
        handle = dry.json()["planId"]
        # After preflight, the immutable generated artifact is the approved
        # snapshot; append does not silently regenerate additional content.
        store.append_event(
            sess.id,
            {"type": "message", "at": at, "message": {"role": "user", "content": "LATE-CANARY"}},
        )
        bundle = post("bundle", {"planId": handle})
        assert bundle.status_code == 200, bundle.text
        assert bundle.headers["cache-control"] == "no-store"
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as zip_file:
            for name in zip_file.namelist():
                assert sess.id not in name
                assert b"CANARY" not in zip_file.read(name)
            manifest = json.loads(zip_file.read("manifest.json"))
            assert manifest["analysis_only"] is True
        assert post("bundle", {"planId": handle}).status_code == 409

        # Full-text only on explicit selected scope, confirmation and matching rules.
        preview = post("preview", {}).json()
        scope["previewId"] = preview["previewId"]
        dry = post(
            "dry-run",
            {
                **scope,
                "content_mode": "full_text",
                "adhoc_keywords": ["PRIVATE-CANARY", "SECOND-CANARY", "LATE-CANARY"],
            },
        )
        assert dry.status_code == 200, dry.text
        handle = dry.json()["planId"]
        assert post("bundle", {"planId": handle}).status_code == 400
        rev = client.get("/api/audit/redact-rules").json()["revision"]
        response = client.put(
            "/api/audit/redact-rules",
            json={
                "expectedRevision": rev,
                "operationId": "rule-first",
                "keywords": ["OTHER-CANARY"],
            },
        )
        assert response.status_code == 200, response.text
        assert post("bundle", {"planId": handle, "confirmText": True}).status_code == 409
