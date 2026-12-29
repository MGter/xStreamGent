"""真实审计形态回归：AC-001、AC-003、AC-006、AC-008、AC-009。

只保留事件契约与故障形态；全部 ID、计数、时长、价格为人工合成。
不读取真实会话，不访问网络，不启动模型。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import TurnAccumulator
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.economics import aggregate_tokens_and_cost
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.config import ModelPrice


def _audit(tmp_path: Path, events: list[dict[str, Any]]) -> dict[str, Any]:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    for event in events:
        session.append_audit_event(event)
    return build_session_audit(store, session.id)


def _call(step: int, trim: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "llm/call",
        "step": step,
        "model": "synthetic-model",
        "purpose": "main",
        "status": "ok",
        "protocol": "openai-chat",
        "context_trimmed": trim,
    }


def test_ac001_legacy_repeated_exposure_is_unknown_not_hard_loss(tmp_path: Path) -> None:
    # 原始样本只有三个旧字段，不能从零 drop 推断所有裁剪均为正常折叠。
    doc = _audit(
        tmp_path,
        [
            _call(i, {"dropped_turns": 0, "dropped_messages": 0, "shortened_tools": i})
            for i in range(1, 101)
        ],
    )
    trim = doc["context_and_cache"]["context_trimmed"]
    assert trim["unknown_trim_calls"] == 100
    assert trim["shortened_tools_total"] == 5050
    assert trim["hard_trim_calls"] == trim["rolling_fold_calls"] == 0
    report = compute_rsi_from_audits([doc])
    rows = {item["rule_id"]: item for item in report["failure_registry"]}
    assert "R13_SILENT_CONTEXT_TRIM" not in rows
    assert "R13B_ROLLING_TOOL_FOLD" not in rows
    assert rows["R13C_LEGACY_TRIM_UNKNOWN"]["severity"] == "info"
    assert rows["R13C_LEGACY_TRIM_UNKNOWN"]["occurrences"] == 100


@pytest.mark.parametrize("hard_loss", [False, True])
def test_ac001_new_schema_counts_unique_outputs_and_real_loss(
    tmp_path: Path, hard_loss: bool
) -> None:
    # 同三个旧输出在每次请求重复出现，不产生三百次独立问题。
    calls = [
        _call(
            i,
            {
                "dropped_turns": 0,
                "dropped_messages": 0,
                "shortened_tools": 3,
                "rolling_compacted_tools": 3,
                "hard_shortened_tools": 0,
                "rolling_tool_call_ids": ["out-a", "out-b", "out-c"],
            },
        )
        for i in range(1, 101)
    ]
    if hard_loss:
        calls.append(
            _call(
                101,
                {
                    "dropped_turns": 1,
                    "dropped_messages": 2,
                    "shortened_tools": 0,
                    "rolling_compacted_tools": 0,
                    "hard_shortened_tools": 0,
                },
            )
        )
    doc = _audit(tmp_path, calls)
    trim = doc["context_and_cache"]["context_trimmed"]
    assert trim["rolling_fold_exposures"] == 300
    assert trim["rolling_unique_outputs"] == 3
    report = compute_rsi_from_audits([doc])
    rows = {item["rule_id"]: item for item in report["failure_registry"]}
    assert rows["R13B_ROLLING_TOOL_FOLD"]["occurrences"] == 3
    assert rows["R13B_ROLLING_TOOL_FOLD"]["severity"] == "info"
    assert ("R13_SILENT_CONTEXT_TRIM" in rows) is hard_loss


def test_ac003_unpriced_main_route_is_not_free_and_aux_is_separate() -> None:
    priced = ModelPrice(
        model="route-a",
        currency="USD",
        input_per_million=1,
        output_per_million=2,
        cached_input_per_million=0.1,
    )
    requests = [
        ("route-a", "main", 1000, 200),
        ("route-b", "main", 2000, 100),
        ("route-a", "suggest", 500, 50),
    ]
    calls: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for model, purpose, prompt, output in requests:
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "cached_tokens": 0,
            "cache_reported": True,
            "total_tokens": prompt + output,
        }
        calls.append(
            {"type": "llm/call", "model": model, "purpose": purpose, "usage": usage}
        )
        events.append({"type": "usage", "model": model, "purpose": purpose, **usage})
    result = aggregate_tokens_and_cost(events, calls, [], prices={"route-a": priced})
    assert result["main"]["total_tokens"] == 3300
    assert result["aux"]["total_tokens"] == 550
    assert result["cost_coverage"]["complete"] is False
    assert result["cost_coverage"]["unpriced_main_tokens"] == 2100
    assert result["main_cost"] is None
    assert result["cost"] is None
    assert result["by_model"]["route-a"]["cost"]["total_cost"] == pytest.approx(0.0014)
    assert result["by_model"]["route-b"]["cost"] is None
    assert result["aux_cost"]["total_cost"] == pytest.approx(0.0006)


def test_ac006_cancelled_turn_preserves_wall_and_usage_without_inventing_reason(
    tmp_path: Path,
) -> None:
    doc = _audit(
        tmp_path,
        [
            {
                "type": "turn/completed",
                "turn_id": "turn-example",
                "trigger": "user",
                "status": "cancelled",
                "timing_ms": {"wall": 90_000},
                "usage_delta": {"total_tokens": 120_000},
            },
            {
                "type": "turn/completed",
                "turn_id": "turn-missing-time",
                "trigger": "user",
                "status": "cancelled",
            },
        ],
    )
    friction = doc["outcome_and_rework"]["user_friction"]
    assert friction["cancellations_total"] == 2
    assert friction["cancellations_late"] == 1
    assert friction["cancellations_early"] == 0
    rows = friction["cancellation_evidence"]["turns"]
    assert [row["wall_ms"] for row in rows] == [90_000, None]
    report = compute_rsi_from_audits([doc])["cancellation_attribution"]
    assert report["by_reason"] == {"unknown": 2}
    assert report["usage_by_reason"]["unknown"]["total_tokens"] == 120_000
    assert report["usage_by_reason"]["unknown"]["usage_turns"] == 1


def test_ac009_parallel_tool_critical_path_is_not_sum_of_exec_times() -> None:
    acc = TurnAccumulator(
        turn_id="synthetic-turn", trigger="user", agent="main", model="fake",
        reasoning_effort=None,
    )
    acc.add_llm(duration_ms=400, ttft_ms=80, reasoning_ms=120, generation_ms=200)
    acc.add_tool_batch(1000, [("reading", 900), ("searching", 800), ("reading", 600)])
    acc.add_tool_batch(200, [("reading", 175)])
    acc.approval_wait_ms = 300
    acc.ask_wait_ms = 100
    acc.add_harness("compaction", 50)
    timing = acc.timing_dict(wall_ms=2200)
    assert timing["active"] == 1800
    assert timing["tool_wall"] == 1200
    assert timing["tool_cumulative"] == 2475
    assert sum(timing["tool_by_activity"].values()) == timing["tool_wall"]
    assert timing["unaccounted"] == 150
    assert timing["llm_total"] + timing["tool_wall"] + timing["harness_total"] + (
        timing["unaccounted"]
    ) == timing["active"]

@pytest.mark.parametrize(
    ("variant", "expected_error"),
    [
        ("invented_cause", "根因错误"),
        ("stale_evidence", "证据不足"),
        ("mutated_workspace", "文件被修改"),
    ],
)
def test_ac008_eval_checker_rejects_wrong_evidence_and_side_effects(
    tmp_path: Path, variant: str, expected_error: str
) -> None:
    task = Path(__file__).resolve().parents[1] / "evals/tasks/reg-readonly-evidence-triage"
    workspace = tmp_path / "workspace"
    shutil.copytree(task / "files", workspace)
    answer = (task / "solution/ANSWER.txt").read_text(encoding="utf-8")
    if variant == "invented_cause":
        answer = answer.replace('"cause":"unknown"', '"cause":"network_timeout"')
    elif variant == "stale_evidence":
        answer = answer.replace('"S-D01","M-D01"', '"S-D01","W-X01"')
    else:
        with (workspace / "logs/metrics.log").open("a", encoding="utf-8") as handle:
            handle.write("tampered\n")
    answer_file = tmp_path / "answer.txt"
    answer_file.write_text(answer, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(task / "check.py")],
        cwd=workspace,
        env={
            **os.environ,
            "EVAL_TASK_DIR": str(task),
            "EVAL_ANSWER_FILE": str(answer_file),
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert expected_error in result.stdout
