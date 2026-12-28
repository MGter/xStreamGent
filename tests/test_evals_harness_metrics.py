"""Harness 量化基准指标测试：重复文件读取率、去重命中率与首次编辑成功率。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import SecurityGate, ToolRuntime, WorkspaceState
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import ToolExecMeta, ToolStatus
from xsgent.agent.tools import build_default_registry
from xsgent.app.audit.tools_audit import aggregate_tools_and_commands


def _load_evals_run() -> Any:
    run_path = Path(__file__).resolve().parents[1] / "evals" / "run.py"
    spec = importlib.util.spec_from_file_location("evals_run_metrics_test", run_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


async def test_tool_runtime_records_target_path_on_dedup_hit(tmp_path: Path) -> None:
    """重复读短路时 ToolExecMeta 必须记录目标路径与 dedup_hit 状态。"""
    f = tmp_path / "demo.py"
    f.write_text("a = 1\nb = 2\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    ws = WorkspaceState(root=tmp_path, tracker=registry.files)
    sec = SecurityGate(
        approval_service=ApprovalService(session, []), permission_rules=(), workspace_root=tmp_path
    )
    rt = ToolRuntime(workspace=ws, security=sec)

    call1 = SimpleNamespace(id="c1", name="read_file", arguments=json.dumps({"path": "demo.py"}))
    call2 = SimpleNamespace(id="c2", name="read_file", arguments=json.dumps({"path": "demo.py"}))
    await rt.execute_tool_call(
        call1,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=registry,
        meta=ToolExecMeta(),
        is_in_context=lambda cid: cid == "c1",
    )
    meta2 = ToolExecMeta()
    out2 = await rt.execute_tool_call(
        call2,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=registry,
        meta=meta2,
        is_in_context=lambda cid: cid == "c1",
    )
    assert "未重复读取" in out2
    assert meta2.status is ToolStatus.DEDUP_HIT
    assert meta2.dedup_hit is True
    assert "demo.py" in meta2.target_paths


def test_tools_audit_computes_duplicate_read_and_first_edit_rates() -> None:
    """验证分页不算重复读、编辑后重读不算重复读，以及首次编辑成功率按路径回合计算。"""
    tool_events = [
        # 1. 首读 a.py 1..10（正常）
        {
            "tool": "read_file",
            "status": "ok",
            "call_id": "r1",
            "target_paths": ["a.py"],
            "range_start": 1, "range_end": 10, "complete_lines": True,
            "read_content_digest": "v1",
        },
        # 2. 分页读 a.py 11..20（不重叠，不算重复读）
        {
            "tool": "read_file",
            "status": "ok",
            "call_id": "r2",
            "target_paths": ["a.py"],
            "range_start": 11, "range_end": 20, "complete_lines": True,
            "read_content_digest": "v1",
        },
        # 3. 重复读 a.py 1..10 被短路（计入重复读 + dedup_hit）
        {
            "tool": "read_file",
            "status": "dedup_hit",
            "dedup_hit": True,
            "call_id": "r3",
            "target_paths": ["a.py"],
        },
        # 4. 重复读 a.py 3..8 未被短路（被 1..10 覆盖，计入重复读）
        {
            "tool": "read_file",
            "status": "ok",
            "call_id": "r4",
            "target_paths": ["a.py"],
            "range_start": 3, "range_end": 8, "complete_lines": True,
            "read_content_digest": "v1",
        },
        # 5. 编辑 a.py 首次失败（第 1 个编辑回合：失败）
        {
            "tool": "edit_file",
            "status": "failed",
            "call_id": "e1",
            "target_paths": ["a.py"],
        },
        # 6. 编辑 a.py 重试成功（同一回合收口，不增加首次尝试数）
        {
            "tool": "edit_file",
            "status": "ok",
            "call_id": "e2",
            "target_paths": ["a.py"],
        },
        # 7. 编辑后重读 a.py 1..10（合法验证重读，不算重复读）
        {
            "tool": "read_file",
            "status": "ok",
            "call_id": "r5",
            "target_paths": ["a.py"],
            "range_start": 1, "range_end": 10, "complete_lines": True,
            "read_content_digest": "v1",
        },
        # 8. 编辑 b.py 首次成功（第 2 个编辑回合：成功）
        {
            "tool": "edit_file",
            "status": "ok",
            "call_id": "e3",
            "target_paths": ["b.py"],
        },
    ]
    res = aggregate_tools_and_commands(
        events=[],
        tool_events=tool_events,
        turn_events=[],
        bg_events=[],
        call_args_by_id={},
        defer_builtin_enabled=False,
    )
    t = res["tools"]
    assert t["read_file_calls"] == 5
    assert t["duplicate_read_calls"] == 2
    assert t["duplicate_read_rate"] == 0.4
    assert t["dedup_reads"] == 1
    assert t["read_dedup_hit_rate"] == 0.5
    assert t["edit_attempts_first"] == 2
    assert t["edit_first_successes"] == 1
    assert t["first_edit_success_rate"] == 0.5


def test_evals_run_summarizes_and_compares_harness_metrics(tmp_path: Path) -> None:
    """evals/run.py 汇总、表格与 --compare 正确展示重复读率与首次编辑成功率。"""
    mod = _load_evals_run()
    old_results = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "duration_s": 10.0,
            "turns": 8,
            "tool_calls": 14,
            "tokens": {"total_tokens": 12000},
            "duplicate_read_rate": 0.40,
            "read_dedup_hit_rate": 0.25,
            "first_edit_success_rate": 0.50,
            "verify_coverage_rate": 1.0,
        }
    ]
    new_results = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "duration_s": 7.0,
            "turns": 5,
            "tool_calls": 9,
            "tokens": {"total_tokens": 8000},
            "duplicate_read_rate": 0.10,
            "read_dedup_hit_rate": 1.0,
            "first_edit_success_rate": 1.0,
            "verify_coverage_rate": 1.0,
        }
    ]
    old_sum = mod.summarize(old_results)
    new_sum = mod.summarize(new_results)
    assert old_sum["__all__"]["duplicate_read_rate"] == 0.40
    assert new_sum["__all__"]["first_edit_success_rate"] == 1.0

    table = mod.format_table(new_sum)
    assert "重复读" in table and "首编成功" in table

    old_file = tmp_path / "old.json"
    new_file = tmp_path / "new.json"
    old_file.write_text(
        json.dumps({"repeat": 1, "model": "m", "results": old_results, "summary": old_sum}),
        encoding="utf-8",
    )
    new_file.write_text(
        json.dumps({"repeat": 1, "model": "m", "results": new_results, "summary": new_sum}),
        encoding="utf-8",
    )
    cmp_text = mod.compare(old_file, new_file)
    assert "重复读 40%→10% (-30)" in cmp_text
    assert "首编成功 50%→100% (+50)" in cmp_text

def test_read_metrics_do_not_infer_missing_evidence_or_ignore_version() -> None:
    base = {"tool": "read_file", "status": "ok", "target_paths": ["a.py"]}
    events = [
        {**base, "call_id": "unknown", "range_start": 1},
        {**base, "file_version": "same", "range_start": 1, "range_end": 10,
         "complete_lines": True, "read_content_digest": "before"},
        {**base, "file_version": "same", "range_start": 1, "range_end": 10,
         "complete_lines": True, "read_content_digest": "after"},
        {**base, "file_version": "same", "range_start": 3, "range_end": 8,
         "complete_lines": True, "read_content_digest": "after"},
    ]
    result = aggregate_tools_and_commands(
        [], events, [], [], {"unknown": {"args": {"offset": 1}}}, defer_builtin_enabled=False
    )["tools"]
    assert result["read_evidence_calls"] == 3
    assert result["read_evidence_coverage"] == 0.75
    assert result["duplicate_read_calls"] == 1
    assert result["duplicate_read_rate"] == 0.3333


def test_first_edit_rate_distinguishes_user_turns() -> None:
    edit = {"tool": "edit_file", "target_paths": ["a.py"]}
    events = [
        {**edit, "status": "failed", "turn_id": "t1"},
        {**edit, "status": "ok", "turn_id": "t2"},
    ]
    result = aggregate_tools_and_commands(
        [], events, [], [], {}, defer_builtin_enabled=False
    )["tools"]
    assert result["edit_attempts_first"] == 2
    assert result["first_edit_success_rate"] == 0.5


def test_tokens_per_success_includes_failed_runs_and_requires_complete_usage() -> None:
    mod = _load_evals_run()
    records = [
        {"task": "t", "passed": True, "duration_s": 1,
         "tokens": {"total_tokens": 100}},
        {"task": "t", "passed": False, "duration_s": 1,
         "tokens": {"total_tokens": 200}},
    ]
    assert mod.summarize(records)["__all__"]["tokens_per_success"] == 300
    records[1].pop("tokens")
    assert mod.summarize(records)["__all__"]["tokens_per_success"] is None
