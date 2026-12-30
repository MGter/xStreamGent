"""0037 PR3 回归测试：审计聚合状态对象、Web 审计路由分组、merge_queue.deliver 阶段拆解。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

from xsgent.agent.toolchain.merge_queue import (
    DeliveryReport,
    MergeQueue,
    QueueCandidate,
)
from xsgent.agent.toolchain.task_contract import TaskContract
from xsgent.app.audit.multi_audit import ContextAndDiscoveryAccumulator
from xsgent.web.hub import HubError
from xsgent.web.read_cache import SingleflightCache
from xsgent.web.routes.audit import (
    ALLOWED_REVIEW_VERDICTS,
    AuditRouteBindings,
    make_audit_routes,
)

# ---------------------------------------------------------------------------
# 1. ContextAndDiscoveryAccumulator 黄金口径与边界回归
# ---------------------------------------------------------------------------


def test_context_and_discovery_accumulator_empty_nulls() -> None:
    acc = ContextAndDiscoveryAccumulator()
    assert acc.context_roi_summary() == {
        "unexpected_cold_starts": 0,
        "ttl_cold_starts": 0,
        "calls_trimmed": 0,
        "definition_version": "context-trim-v3",
        "hard_trim_calls": 0,
        "hard_shortened_tools_total": 0,
        "rolling_fold_calls": 0,
        "rolling_fold_exposures": 0,
        "rolling_unique_outputs": 0,
        "unknown_trim_calls": 0,
        "dropped_turns_total": 0,
        "shortened_tools_total": 0,
        "compactions_analyzed": 0,
        "pre_files": 0,
        "reread_files": 0,
        "post_compaction_reread_rate": None,
        "total_token_steps": 0,
        "files_read": 0,
        "files_used": 0,
        "wasted_read_rate": None,
    }
    assert acc.discovery_summary() == {
        "search_calls": 0,
        "empty_searches": 0,
        "empty_search_rate": None,
        "searches_followed_by_call": 0,
        "search_to_call_rate": None,
        "mcp_call_invocations": 0,
        "deferred_builtin_calls": 0,
        "deferred_builtin_bypasses": 0,
        "symbol_calls": 0,
        "raw_explore_calls": 0,
        "symbol_adoption_rate": None,
    }
    assert acc.filter_roi_summary() == {
        "compacted_count": 0,
        "recalled_count": 0,
        "spill_recall_rate": None,
        "raw_chars_total": 0,
        "compacted_chars_total": 0,
        "saved_chars_total": 0,
        "est_saved_tokens": 0,
        "compression_ratio": None,
        "fallback_count": 0,
        "by_fallback_reason": {},
        "unrecalled_retry_suspects": 0,
    }


def test_context_and_discovery_accumulator_multi_doc_rounding() -> None:
    acc = ContextAndDiscoveryAccumulator()
    acc.ingest(
        {
            "context_and_cache": {
                "unexpected_cold_starts_count": 2,
                "ttl_cold_starts_count": 1,
                "context_trimmed": {
                    "calls_trimmed": 3,
                    "dropped_turns_total": 5,
                    "shortened_tools_total": 4,
                },
                "post_compaction_reread": {
                    "compactions_analyzed": 1,
                    "pre_files": 6,
                    "reread_files": 2,
                },
                "residency_cost": {"total_token_steps": 1200},
                "read_efficiency": {"files_read": 10, "files_used": 7},
            },
            "tools": {
                "discovery_funnel": {
                    "search_calls": 4,
                    "empty_searches": 1,
                    "searches_followed_by_call": 3,
                    "mcp_call_invocations": 2,
                    "deferred_builtin_calls": 5,
                    "deferred_builtin_bypasses": 1,
                },
                "symbol_nav": {"symbol_calls": 3, "raw_explore_calls": 6},
            },
            "commands": {
                "compaction_stats": {
                    "compacted_count": 4,
                    "recalled_count": 1,
                    "raw_chars_total": 1000,
                    "compacted_chars_total": 350,
                    "fallback_count": 2,
                    "by_fallback_reason": {"binary": 1, "timeout": 1},
                    "unrecalled_retry_suspects": 1,
                }
            },
        }
    )
    acc.ingest(
        {
            "context_and_cache": {
                "post_compaction_reread": {
                    "compactions_analyzed": 1,
                    "pre_files": 4,
                    "reread_files": 1,
                },
                "residency_cost": {"total_token_steps": 800},
                "read_efficiency": {"files_read": 5, "files_used": 4},
            },
            "tools": {
                "discovery_funnel": {
                    "search_calls": 2,
                    "empty_searches": 1,
                    "searches_followed_by_call": 1,
                },
                "symbol_nav": {"symbol_calls": 1, "raw_explore_calls": 2},
            },
            "commands": {
                "compaction_stats": {
                    "compacted_count": 2,
                    "recalled_count": 1,
                    "raw_chars_total": 500,
                    "compacted_chars_total": 200,
                    "fallback_count": 1,
                    "by_fallback_reason": {"binary": 2},
                    "unrecalled_retry_suspects": 2,
                }
            },
        }
    )

    cx = acc.context_roi_summary()
    assert cx["unexpected_cold_starts"] == 2
    assert cx["ttl_cold_starts"] == 1
    assert cx["post_compaction_reread_rate"] == round(3 / 10, 4)
    assert cx["total_token_steps"] == 2000
    assert cx["wasted_read_rate"] == round(4 / 15, 4)

    ds = acc.discovery_summary()
    assert ds["search_calls"] == 6
    assert ds["empty_search_rate"] == round(2 / 6, 4)
    assert ds["search_to_call_rate"] == round(4 / 6, 4)
    assert ds["symbol_adoption_rate"] == round(4 / 12, 4)

    fl = acc.filter_roi_summary()
    assert fl["spill_recall_rate"] == round(2 / 6, 4)
    assert fl["saved_chars_total"] == 950
    assert fl["est_saved_tokens"] == 950 // 3
    assert fl["compression_ratio"] == round(550 / 1500, 4)
    assert fl["by_fallback_reason"] == {"binary": 3, "timeout": 1}
    assert fl["unrecalled_retry_suspects"] == 3


# ---------------------------------------------------------------------------
# 2. Web Audit Routes 最小绑定、鉴权与同源门禁
# ---------------------------------------------------------------------------


def _make_audit_test_app(
    tmp_path: Path,
    *,
    allowed: bool = True,
    same_origin: bool = True,
) -> Starlette:
    fake_store = SimpleNamespace(
        directory=tmp_path,
        exists=lambda _sid: True,
        read_events=lambda _sid: [],
    )
    fake_hub: Any = SimpleNamespace(
        store=fake_store,
        root=tmp_path,
        read_cache=SingleflightCache(),
    )

    async def _view_for(_req: Request) -> Any:
        return SimpleNamespace(session=SimpleNamespace(id="sess-default"))

    async def _read_json(req: Request) -> dict[str, Any]:
        data = await req.json()
        if not isinstance(data, dict):
            raise HubError("JSON 请求体必须是对象")
        return data

    bindings = AuditRouteBindings(
        hub=fake_hub,
        is_allowed=lambda _req: allowed,
        same_origin=lambda _req: same_origin,
        resolve_session_id=lambda sid: sid.strip() or "sess-default",
        view_for=_view_for,
        read_json_body=_read_json,
        user_errors=(HubError, ValueError, OSError),
    )
    routes = make_audit_routes(bindings)
    return Starlette(routes=routes)


def test_make_audit_routes_paths_and_methods(tmp_path: Path) -> None:
    app = _make_audit_test_app(tmp_path)
    routes = [r for r in app.routes if isinstance(r, Route)]
    by_path = {r.path: r.methods for r in routes}
    assert set(by_path.keys()) == {
        "/api/audit/data",
        "/api/audit/multi",
        "/api/audit/choices",
        "/api/audit/traces",
        "/api/audit/compare",
        "/api/audit/review",
        "/api/audit/to-eval",
        "/api/audit/export",
        "/api/audit/export/preview",
        "/api/audit/export/dry-run",
        "/api/audit/export/bundle",
        "/api/audit/export/progress",
        "/api/audit/export/job",
        "/api/audit/export/cancel",
        "/api/audit/export/archives",
        "/api/audit/export/archive/download",
        "/api/audit/export/archive/delete",
        "/api/audit/redact-rules",
        "/api/audit/redact-rules/test",
    }
    assert "POST" in (by_path["/api/audit/review"] or set())
    assert "POST" in (by_path["/api/audit/to-eval"] or set())
    for path, methods in by_path.items():
        if path.startswith("/api/audit/export/"):
            assert methods == {"POST"}
    assert "approved" in ALLOWED_REVIEW_VERDICTS


def test_audit_routes_auth_and_csrf_guards(tmp_path: Path) -> None:
    # Unauthenticated -> 401
    unauth_client = TestClient(_make_audit_test_app(tmp_path, allowed=False))
    assert unauth_client.get("/api/audit/data").status_code == 401
    assert unauth_client.get("/api/audit/export").status_code == 401
    assert unauth_client.post("/api/audit/review", json={}).status_code == 401

    # Cross-origin POST -> 401
    csrf_client = TestClient(_make_audit_test_app(tmp_path, allowed=True, same_origin=False))
    assert csrf_client.post("/api/audit/review", json={"session_id": "s1"}).status_code == 401
    assert csrf_client.post("/api/audit/to-eval", json={"session_id": "s1"}).status_code == 401
    for suffix in ("progress", "job", "cancel", "archives", "archive/download", "archive/delete"):
        assert unauth_client.post("/api/audit/export/" + suffix, json={}).status_code == 401
        assert csrf_client.post("/api/audit/export/" + suffix, json={}).status_code == 401

    # Authenticated + same-origin validation errors -> 400
    ok_client = TestClient(_make_audit_test_app(tmp_path, allowed=True, same_origin=True))
    bad_verdict = ok_client.post(
        "/api/audit/review",
        json={"session_id": "s1", "verdict": "invalid_verdict"},
    )
    assert bad_verdict.status_code == 400
    assert "非法的 verdict" in bad_verdict.json()["error"]

    missing_slice = ok_client.get("/api/audit/compare")
    assert missing_slice.status_code == 400
    assert "缺少切片参数" in missing_slice.json()["error"]

    bad_date = ok_client.get("/api/audit/compare?split_date=2026/01/01")
    assert bad_date.status_code == 400
    assert "YYYY-MM-DD" in bad_date.json()["error"]


# ---------------------------------------------------------------------------
# 3. MergeQueue._prepare_delivery_plan 门禁拆解回归
# ---------------------------------------------------------------------------


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return head


def test_merge_queue_prepare_delivery_plan_blocks(tmp_path: Path) -> None:
    head = _init_git_repo(tmp_path)
    queue = MergeQueue(tmp_path, target_ref="main")

    # 1. Empty queue -> blocked, consistent=True
    empty_report = queue.deliver(merge_permission=False)
    assert isinstance(empty_report, DeliveryReport)
    assert empty_report.ready is False
    assert empty_report.consistent is True
    assert empty_report.mode == "blocked"

    # 2. Pending unknown_conflict -> blocked with pending_delivery_conflict
    queue.state.pending_delivery = {
        "operation_id": "op-1",
        "status": "unknown_conflict",
        "expected_old_head": head,
        "combo_commit": "deadbeef" * 5,
        "tasks": ["t1"],
    }
    queue._save()
    conflict_report = queue.deliver(merge_permission=False)
    assert conflict_report.ready is False
    assert conflict_report.consistent is False
    assert conflict_report.test_report["error"] == "pending_delivery_conflict"

    # 3. Clear conflict, add stale/non-passed candidate -> blocked
    queue.state.pending_delivery = None
    queue.state.candidates["t1"] = QueueCandidate(
        contract=TaskContract(
            task_id="t1",
            base_commit=head,
            contract="c",
            goal="g",
            write_scope=["README.md"],
        ),
        candidate_commit=head,
        state="passed",
        verified_target_head="0" * 40,
        verified_combo_commit="1" * 40,
    )
    queue._save()
    stale_report = queue.deliver(merge_permission=False)
    assert stale_report.ready is False
    assert stale_report.consistent is False
    assert queue.state.candidates["t1"].state == "stale"
