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


def _wait(control: EvaluationControl, job_id: str, *, timeout: float = 20):
    deadline = time.monotonic() + timeout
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
    control = EvaluationControl(detach_workers=False)
    job_id = uuid.uuid4().hex
    control.start({"mode": "preflight", "id": job_id})
    try:
        with pytest.raises(EvaluationError, match="正在运行"):
            control.source_sync(lambda: pytest.fail("不得在评测运行时同步源码"))
    finally:
        control.close(pause_active=True)
    job = _wait(control, job_id)
    assert job["status"] not in evaluation.ACTIVE
    assert control.source_sync(lambda: "ok") == "ok"


def test_close_keeps_detached_worker_running_across_web_restart(tmp_path, monkeypatch):
    """默认 detached 模式下，Web close() 不会暂停或中断运行中的评测 worker。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    control = EvaluationControl(detach_workers=True)
    job_id = uuid.uuid4().hex
    control.start({"mode": "preflight", "id": job_id})
    control.close()
    assert not (control.root / job_id / "pause").exists()
    # 新建控制实例模拟 Web 重启后接续观测同一任务直至完成。
    restarted = EvaluationControl(detach_workers=True)
    job = _wait(restarted, job_id, timeout=120)
    assert job["status"] == "complete"
    assert job["reason"] == "preflight_finished"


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


def test_worker_value_error_exposes_safe_message(tmp_path, monkeypatch):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    control = EvaluationControl()
    control._ensure()
    job_id = uuid.uuid4().hex
    path = control.root / job_id
    path.mkdir()
    evaluation._write(path / "job.json", {
        "id": job_id, "status": "queued", "mode": "live", "created_at": time.time(),
        "planned": 12, "phase": "pilot",
    })

    def _bad_cfg(_path: Path, _job: dict[str, Any]) -> None:
        raise ValueError("真实评测需要隔离配置（禁止额外工作目录和外部执行扩展）")

    monkeypatch.setattr(evaluation, "_execute", _bad_cfg)
    monkeypatch.setattr(evaluation.threading.Thread, "start", lambda self: None)
    evaluation._worker(job_id)
    saved = evaluation._read(path / "job.json")
    assert saved["status"] == "failed"
    assert saved["reason"] == "worker_failed"
    assert saved["error"] == "真实评测需要隔离配置（禁止额外工作目录和外部执行扩展）"


def test_prices_merge_magpie_and_config_overrides(tmp_path, monkeypatch):
    from xsgent.config import ModelPrice

    monkeypatch.setattr(
        evaluation,
        "effective_model_prices",
        lambda: {
            "codex/gpt-6.2-sol": ModelPrice(
                model="codex/gpt-6.2-sol",
                input_per_million=2.0,
                output_per_million=10.0,
                cached_input_per_million=0.1,
                currency="USD",
            ),
            "local/cny-model": ModelPrice(
                model="local/cny-model",
                input_per_million=1.0,
                output_per_million=2.0,
                currency="CNY",
            ),
        },
    )
    rows = evaluation._prices()
    assert [r["model"] for r in rows] == ["codex/gpt-6.2-sol"]
    assert rows[0]["input_per_million"] == 2.0


def test_export_and_delete_evaluation_job_routes(tmp_path: Path):
    control = EvaluationControl(tmp_path)
    control._ensure()
    done_id = uuid.uuid4().hex
    done_dir = control.root / done_id
    done_dir.mkdir()
    evaluation._write(done_dir / "job.json", {
        "id": done_id,
        "mode": "fake",
        "phase": "full",
        "status": "complete",
        "version": "0.39.2",
        "created_at": 1767140000.0,
        "planned": 60,
        "completed": 60,
        "sha": "a" * 40,
    })
    evaluation._write(done_dir / "ledger.json", {
        "mode": "fake",
        "budget_guard": {"completed_attempts": 60, "planned_attempts": 60},
        "summary_by_strategy": {"single": {"runs": 30, "pass_rate": 0.9}},
    })

    running_id = uuid.uuid4().hex
    running_dir = control.root / running_id
    running_dir.mkdir()
    evaluation._write(running_dir / "job.json", {
        "id": running_id,
        "mode": "fake",
        "status": "running",
        "version": "0.39.2",
        "created_at": 1767140100.0,
        "planned": 60,
    })
    (running_dir / "ledger.json.lock").write_text("locked", encoding="utf-8")

    app = Starlette(routes=make_evaluation_routes(
        control,
        is_allowed=lambda request: request.headers.get("x-test-auth") == "yes",
        same_origin=lambda request: request.headers.get("origin") == "http://testserver",
        read_json_body=lambda request: request.json(),
    ))
    with TestClient(app) as client:
        # Unauthenticated export blocked
        assert client.get(f"/api/evaluation/{done_id}/export").status_code == 401
        headers = {"x-test-auth": "yes", "origin": "http://testserver"}

        # Snapshot includes version
        snap = client.get("/api/evaluation", headers=headers).json()
        done_view = next(j for j in snap["jobs"] if j["id"] == done_id)
        assert done_view["version"] == "0.39.2"

        # Export returns downloadable JSON with version and date in filename
        exp = client.get(f"/api/evaluation/{done_id}/export", headers=headers)
        assert exp.status_code == 200
        assert "attachment;" in exp.headers["content-disposition"]
        assert "v0.39.2" in exp.headers["content-disposition"]
        body = exp.json()
        assert body["schema_version"] == 1
        assert body["job"]["id"] == done_id
        assert body["job"]["version"] == "0.39.2"

        # Running/locked job cannot be deleted
        refuse = client.post(
            "/api/evaluation/delete", headers=headers,
            json={"id": running_id, "acknowledge_delete": True},
        )
        assert refuse.status_code == 409
        assert running_dir.exists()

        # Completed job can be deleted cleanly
        assert client.post(
            "/api/evaluation/delete", headers=headers, json={"id": done_id},
        ).status_code == 409
        deleted = client.post(
            "/api/evaluation/delete", headers=headers,
            json={"id": done_id, "acknowledge_delete": True},
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": done_id, "cleanup_pending": False}
        assert not done_dir.exists()
        assert client.get(f"/api/evaluation/{done_id}/export", headers=headers).status_code == 404


def test_delete_unknown_paid_attempt_cannot_bypass_review_or_replay(tmp_path, monkeypatch):
    control = EvaluationControl(tmp_path)
    control._ensure()
    job_id = uuid.uuid4().hex
    path = control.root / job_id
    path.mkdir()
    evaluation._write(path / "job.json", {
        "id": job_id, "status": "interrupted", "mode": "live", "created_at": time.time(),
        "phase": "pilot", "planned": 60,
    })
    evaluation._write(path / "ledger.json", {
        "budget_guard": {"in_flight": {"task": "py-fix-failing-test"}, "completed_attempts": 1},
    })
    assert not control._summary(evaluation._read(path / "job.json"))["deletable"]
    with pytest.raises(EvaluationError, match="核对"):
        control.delete(job_id, {"acknowledge_delete": True})
    assert path.exists()
    control.review_interrupted(job_id, {"acknowledge_review": True})
    assert control.delete(job_id, {"acknowledge_delete": True})["cleanup_pending"] is False
    assert not path.exists()
    assert control.delete(job_id, {"acknowledge_delete": True})["deleted"] == job_id
    monkeypatch.setattr(evaluation, "_identity", lambda **_: {"sha": "a" * 40})
    with pytest.raises(EvaluationError, match="已删除"):
        control.start({"mode": "fake", "id": job_id})


def test_export_excludes_raw_ledger_and_retries_cleanup(tmp_path, monkeypatch):
    control = EvaluationControl(tmp_path)
    control._ensure()
    job_id = uuid.uuid4().hex
    path = control.root / job_id
    path.mkdir()
    evaluation._write(path / "job.json", {
        "id": job_id, "mode": "fake", "status": "complete", "version": "0.39.2",
        "created_at": time.time(), "planned": 60,
    })
    evaluation._write(path / "ledger.json", {
        "budget_guard": {"completed_attempts": 60, "private": "SENSITIVE_LEDGER_CANARY"},
        "summary_by_strategy": {"single": {
            "runs": 30, "pass_rate": 0.9, "cost_per_successful_task": 3.5,
            "private": "SENSITIVE_LEDGER_CANARY",
        }},
        "provider_snapshot": {"base_url": "https://private.example.invalid/hidden"},
        "results_by_strategy": {"single": [{
            "task": "py-fix-failing-test", "attempt": 1, "passed": True,
            "check_output": "SENSITIVE_LEDGER_CANARY",
        }]},
    })
    _, report = control.export_job(job_id)
    rendered = json.dumps(report)
    assert "SENSITIVE_LEDGER_CANARY" not in rendered
    assert "private.example.invalid" not in rendered
    assert report["job"]["summary"]["single"]["cost_per_successful_task"] is None
    assert report["job"]["attempts"][0]["task"] == "py-fix-failing-test"
    # 原子删除后若进程文件因 Windows 句柄暂时无法清除，下次读取会继续。
    (path / "temporary").mkdir()
    original = evaluation.shutil.rmtree

    def fail_cleanup(_path):
        raise OSError("simulated occupied handle")

    with monkeypatch.context() as m:
        m.setattr(evaluation.shutil, "rmtree", fail_cleanup)
        assert control.delete(job_id, {"acknowledge_delete": True})["cleanup_pending"]
    assert not path.exists()
    assert callable(original)
    control.snapshot()
    assert not any(control._deleted_dir(job_id).iterdir())


@pytest.mark.parametrize(("suite", "task_ids", "strategies"), [
    ("cpp", evaluation.CPP_TASKS, {"single", "swarm_verified"}),
    ("triage", evaluation.TRIAGE_TASKS, {"single", "subagent_readonly"}),
])
def test_specialty_suite_fake_worker_and_sanitized_export(
    tmp_path, monkeypatch, suite, task_ids, strategies,
):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    control = EvaluationControl()
    job_id = uuid.uuid4().hex
    try:
        with pytest.raises(EvaluationError, match="题库"):
            control.start({"mode": "fake", "suite": "../../outside", "id": job_id})
        assert not control.root.exists()
        control.start({"mode": "fake", "suite": suite, "id": job_id})
        with pytest.raises(EvaluationError, match="不一致"):
            control.start({"mode": "fake", "suite": "e1", "id": job_id})
        job = _wait(control, job_id)
        assert job["suite"] == suite and job["status"] == "complete"
        assert job["completed"] == job["planned"] == 60
        assert job["known_cost_usd"] is None
        assert set(job["summary"]) == strategies
        assert {row["strategy"] for row in job["attempts"]} == strategies
        assert {row["task"] for row in job["attempts"]} == set(task_ids)
        _, report = control.export_job(job_id)
        assert report["job"]["suite"] == suite
        assert {row["task_id"] for row in report["evidence"]["attempts"]} == set(
            task_ids
        )
        assert not set(task_ids) & set(evaluation.E1_TASKS)
    finally:
        control.close()
