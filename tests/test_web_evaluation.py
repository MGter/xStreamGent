"""评测 Session：真实免费 runner、费用门禁、重启/重复准入与认证。"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from xsgent.app import evaluation
from xsgent.app.evaluation import EvaluationControl, EvaluationError
from xsgent.web.routes.evaluation import make_evaluation_routes


def _wait(control: EvaluationControl, job_id: str):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = next(j for j in control.snapshot()["jobs"] if j["id"] == job_id)
        if job["status"] not in evaluation.ACTIVE:
            return job
        time.sleep(.05)
    pytest.fail("评测未结算")


def test_fake_session_real_worker_reconnect_and_idempotency(tmp_path, monkeypatch):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-secret-not-for-fake")
    control = EvaluationControl()
    job_id = uuid.uuid4().hex
    try:
        control.start({"mode": "fake", "id": job_id})
        # 重复请求不得派发另一个任务。
        control.start({"mode": "fake", "id": job_id})
        # 第二个控制面模拟刷新、重连后的读取。
        job = _wait(EvaluationControl(), job_id)
        assert job["status"] == "complete"
        assert job["completed"] == job["planned"] == 60
        assert job["known_cost_usd"] is None
        assert len(control.snapshot()["jobs"]) == 1
        ledger = json.loads((control.root / job_id / "ledger.json").read_text())
        assert ledger["mode"] == "fake" and all(
            r["fake"] for rows in ledger["results_by_strategy"].values() for r in rows
        )
        assert "synthetic-secret-not-for-fake" not in json.dumps(ledger)
    finally:
        control.close()


def test_admission_live_requires_confirmation_and_current_prices(tmp_path, monkeypatch):
    control = EvaluationControl(tmp_path)
    monkeypatch.setattr(evaluation, "_source_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(evaluation, "_prices", lambda: [{"model": "synthetic", "currency": "USD"}])
    payload: dict[str, Any] = {"mode": "live", "id": uuid.uuid4().hex, "model": "synthetic"}
    with pytest.raises(EvaluationError, match="额度"):
        control.start(payload)
    payload["acknowledge_cost"] = True
    with pytest.raises(EvaluationError, match="定价"):
        control.start(payload)
    payload["price"] = {"model": "synthetic", "currency": "USD"}
    payload.update(effort="high", attempt_usd=10, pilot_usd=2, total_usd=1,
                   pilot_tokens=1000, total_tokens=2000)
    with pytest.raises(EvaluationError, match="层级"):
        control.start(payload)
    assert not control.root.exists()


def test_interrupted_live_cannot_resume_and_requires_review(tmp_path, monkeypatch):
    control = EvaluationControl(tmp_path)
    control._ensure()
    path = control.root / uuid.uuid4().hex
    path.mkdir()
    evaluation._write(path / "job.json", {
        "id": path.name, "status": "running", "mode": "live", "created_at": time.time(),
        "planned": 60, "phase": "pilot",
    })
    evaluation._write(path / "ledger.json", {
        "budget_guard": {"in_flight": {"task": "py-fix-failing-test"}, "completed_attempts": 1,
                         "planned_attempts": 60},
    })
    job = control.snapshot()["jobs"][0]
    assert job["status"] == "interrupted" and not job["resumable"]
    with pytest.raises(EvaluationError, match="不能安全续跑"):
        control.resume(path.name, {"acknowledge_cost": True})
    with pytest.raises(EvaluationError, match="核对"):
        control.review_interrupted(path.name, {})
    assert control.review_interrupted(path.name, {"acknowledge_review": True})["reviewed"]
    assert not control.snapshot()["jobs"][0]["resumable"]


def test_api_auth_origin_and_no_arbitrary_path(tmp_path: Path):
    control = EvaluationControl(tmp_path)
    app = Starlette(routes=make_evaluation_routes(
        control, is_allowed=lambda request: request.headers.get("x-test-auth") == "yes",
        same_origin=lambda request: request.headers.get("origin") == "http://testserver",
        read_json_body=lambda request: request.json(),
    ))
    with TestClient(app) as client:
        assert client.get("/api/evaluation").status_code == 401
        headers = {"x-test-auth": "yes"}
        assert client.get("/api/evaluation", headers=headers).status_code == 200
        assert client.post("/api/evaluation/start", headers=headers, json={}).status_code == 403
        headers["origin"] = "http://testserver"
        assert client.post("/api/evaluation/start", headers=headers, json={
            "id": "../../bad", "mode": "fake",
        }).status_code == 409
        assert client.post("/api/evaluation/pause", headers=headers, json={
            "id": "../../bad",
        }).status_code == 409


def test_packaged_mode_no_unverified_evaluator(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation, "_source_repo", lambda: None)
    control = EvaluationControl(tmp_path)
    assert not control.snapshot()["available"]
    with pytest.raises(EvaluationError, match="评测器"):
        control.start({"id": uuid.uuid4().hex, "mode": "fake"})


def test_close_pauses_owned_session_and_source_sync_is_exclusive(tmp_path, monkeypatch):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    control = EvaluationControl()
    job_id = uuid.uuid4().hex
    control.start({"mode": "preflight", "id": job_id})
    try:
        with pytest.raises(EvaluationError, match="正在运行"):
            control.source_sync(lambda: pytest.fail("不得在评测运行时同步源码"))
    finally:
        control.close()
    job = _wait(control, job_id)
    assert job["status"] not in evaluation.ACTIVE
    assert control.source_sync(lambda: "ok") == "ok"


@pytest.mark.parametrize(
    ('pending', 'status', 'reason'),
    [(True, 'interrupted', 'worker_interrupted'), (False, 'failed', 'worker_failed')],
)
def test_worker_exception_records_truthful_settlement(
    tmp_path, monkeypatch, pending, status, reason,
):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    control = EvaluationControl()
    control._ensure()
    job_id = uuid.uuid4().hex
    path = control.root / job_id
    path.mkdir()
    evaluation._write(path / "job.json", {
        "id": job_id, "status": "queued", "mode": "live", "created_at": time.time(),
        "planned": 60, "phase": "pilot",
    })
    evaluation._write(path / "ledger.json", {
        "budget_guard": {
            "in_flight": {"task": "py-fix-failing-test"} if pending else None,
            "completed_attempts": 1, "planned_attempts": 60,
        },
    })

    def _boom(_path: Path, _job: dict[str, Any]) -> None:
        raise RuntimeError("simulated worker crash")

    monkeypatch.setattr(evaluation, "_execute", _boom)
    monkeypatch.setattr(evaluation.threading.Thread, "start", lambda self: None)
    evaluation._worker(job_id)
    saved = evaluation._read(path / "job.json")
    assert saved["status"] == status
    assert saved["reason"] == reason
