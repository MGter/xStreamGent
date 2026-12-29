"""0044 stats_only 专用白名单投影测试（RSI / choices / traces / cost 与作用域隔离）。"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from xsgent.agent.choices import choice_history_path
from xsgent.agent.session import SessionStore
from xsgent.agent.trace_audit import trace_audit_path
from xsgent.app.audit.redact import (
    RedactRulesConfig,
    project_choices_stats_only,
    project_cost_stats_only,
    project_rsi_stats_only,
    project_traces_stats_only,
)
from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_export_bundle


def test_project_rsi_choices_traces_cost_drop_all_freeform() -> None:
    rsi = project_rsi_stats_only(
        {
            "sessions_scanned": 2,
            "completeness": {"full": 1, "partial (legacy)": 1},
            "cancellations": {
                "total": 3,
                "by_reason": {"user_cancel": 2, "secret-freeform-reason": 1},
            },
            "registry": [
                {
                    "rule": "R13B",
                    "severity": "info",
                    "status": "open",
                    "occurrences": 5,
                    "affected_sessions": 2,
                    "priority_score": 12.3456,
                    "description": "LEAK_RSI_DESCRIPTION",
                    "evidence": ["LEAK_RSI_EVIDENCE"],
                },
                {
                    "rule": "INVALID_CUSTOM_RULE",
                    "severity": "error",
                    "occurrences": 9,
                },
            ],
            "cost_leaderboard": [
                {
                    "category": "compaction_churn",
                    "uncached_input_tokens": 50000,
                    "task_count": 2,
                    "cost_usd": 1.25,
                    "detail": "LEAK_COST_DETAIL",
                }
            ],
        }
    )
    dumped_rsi = json.dumps(rsi, ensure_ascii=False)
    for canary in (
        "LEAK_RSI_DESCRIPTION",
        "LEAK_RSI_EVIDENCE",
        "LEAK_COST_DETAIL",
        "secret-freeform-reason",
    ):
        assert canary not in dumped_rsi
    assert rsi["cancellations"]["by_reason"] == {"user_cancel": 2, "other": 1}
    assert len(rsi["registry"]) == 1
    assert rsi["registry"][0]["rule"] == "R13B"
    assert rsi["registry"][0]["priority_score"] == 12.346

    choices = project_choices_stats_only(
        [
            {
                "source": "suggest",
                "outcome": "picked",
                "active_dwell_ms": 1200,
                "similarity": 0.9,
                "prompt": "LEAK_CHOICE_PROMPT",
                "session_id": "LEAK_SID",
            },
            {
                "source": "ask",
                "outcome": "custom",
                "latency_ms": 700_000,  # > 600s -> stale
                "similarity": 0.3,
                "custom_text": "LEAK_CUSTOM_TEXT",
            },
        ]
    )
    dumped_choices = json.dumps(choices, ensure_ascii=False)
    for canary in ("LEAK_CHOICE_PROMPT", "LEAK_SID", "LEAK_CUSTOM_TEXT"):
        assert canary not in dumped_choices
    assert choices["total_events"] == 2
    assert choices["by_outcome"]["picked"] == 1
    assert choices["by_outcome"]["custom"] == 1
    assert choices["median_decision_ms"] == 1200
    assert choices["stale_latency_count"] == 1
    assert choices["avg_similarity"] == 0.6

    traces = project_traces_stats_only(
        {
            "suggestions": {"shown": 3, "picked": 1, "adopt_rate": 0.3333},
            "compaction": {"count": 2, "recent": [{"summary": "LEAK_COMP_SUMMARY"}]},
            "mcp_discovery": {
                "searches": 4,
                "by_server": {"secret-corp-mcp": 4},
                "recent": [{"query": "LEAK_MCP_QUERY"}],
            },
            "remote_and_sandbox": {
                "remote_connects": 1,
                "remote_failures": 0,
                "recent": [{"target": "LEAK_SSH_HOST", "error": "LEAK_SSH_ERR"}],
            },
        }
    )
    dumped_traces = json.dumps(traces, ensure_ascii=False)
    for canary in (
        "LEAK_COMP_SUMMARY",
        "secret-corp-mcp",
        "LEAK_MCP_QUERY",
        "LEAK_SSH_HOST",
        "LEAK_SSH_ERR",
    ):
        assert canary not in dumped_traces
    assert traces["mcp_discovery"]["searches"] == 4
    assert traces["compaction"]["count"] == 2

    cost_unpriced = project_cost_stats_only(
        {"tokens_and_cost": {"combined": {"cost_usd": None, "unpriced_calls": 3}}}
    )
    assert cost_unpriced["known_cost_usd"] is None
    assert cost_unpriced["cost_coverage"] == "unpriced"


def test_scoped_export_stats_only_projects_rsi_choices_traces_within_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()

    # 创建两个会话：s_sel 被选中，s_other 未选中
    s_sel = store.create(ws).id
    s_other = store.create(ws).id
    t_in = datetime(2026, 12, 29, 10, 0, tzinfo=UTC).isoformat()
    t_out = datetime(2026, 12, 28, 10, 0, tzinfo=UTC).isoformat()

    with store.path_for(s_sel).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "llm/call",
                    "at": t_in,
                    "model": "test-model",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                }
            )
            + "\n"
        )
    with store.path_for(s_other).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "llm/call",
                    "at": t_in,
                    "model": "test-model",
                    "usage": {"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300},
                }
            )
            + "\n"
        )

    # 写入 choice-history.jsonl：1 条命中（s_sel 窗内）、1 条窗外、1 条未选会话
    ch_path = choice_history_path()
    ch_path.parent.mkdir(parents=True, exist_ok=True)
    ch_records = [
        {
            "type": "user/choice",
            "at": t_in,
            "session_id": s_sel,
            "source": "suggest",
            "outcome": "picked",
            "active_dwell_ms": 800,
            "prompt": "CANARY_CHOICE_IN",
        },
        {
            "type": "user/choice",
            "at": t_out,
            "session_id": s_sel,
            "source": "suggest",
            "outcome": "ignored",
            "prompt": "CANARY_CHOICE_OUT_WINDOW",
        },
        {
            "type": "user/choice",
            "at": t_in,
            "session_id": s_other,
            "source": "suggest",
            "outcome": "custom",
            "prompt": "CANARY_CHOICE_UNSELECTED",
        },
    ]
    ch_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in ch_records) + "\n",
        encoding="utf-8",
    )

    # 写入 global trace：1 条命中（s_sel 窗内）、1 条未选会话
    tr_path = trace_audit_path()
    tr_path.parent.mkdir(parents=True, exist_ok=True)
    tr_records = [
        {
            "type": "remote/connect",
            "at": t_in,
            "session_id": s_sel,
            "ok": True,
            "duration_ms": 42,
            "target": "CANARY_SSH_TARGET",
        },
        {
            "type": "remote/connect",
            "at": t_in,
            "session_id": s_other,
            "ok": False,
            "duration_ms": 99,
            "target": "CANARY_OTHER_SSH",
        },
    ]
    tr_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in tr_records) + "\n",
        encoding="utf-8",
    )

    res = build_scoped_export_bundle(
        store,
        ExportSelection(
            session_ids=[s_sel],
            time_from="2026-12-29T00:00:00Z",
            time_to="2026-12-30T00:00:00Z",
            content_mode="stats_only",
            redact_profile="strict",
        ),
        out_path=tmp_path / "scoped.zip",
        rules_config=RedactRulesConfig(),
    )
    assert res.output_path is not None
    with zipfile.ZipFile(res.output_path) as zf:
        all_bytes = b"".join(zf.read(name) for name in zf.namelist())
        for canary in (
            "CANARY_CHOICE_IN",
            "CANARY_CHOICE_OUT_WINDOW",
            "CANARY_CHOICE_UNSELECTED",
            "CANARY_SSH_TARGET",
            "CANARY_OTHER_SSH",
        ):
            assert canary.encode() not in all_bytes

        summary = json.loads(zf.read("summary/audit-multi.json"))
        choices = json.loads(zf.read("summary/choices.json"))
        traces = json.loads(zf.read("summary/traces.json"))
        rsi = json.loads(zf.read("summary/rsi.json"))

        assert summary["coverage"]["rsi"] == "projected_allowlist"
        assert summary["coverage"]["choices"] == "projected_allowlist"
        assert summary["coverage"]["traces"] == "projected_allowlist"
        assert choices["total_events"] == 1
        assert choices["by_outcome"]["picked"] == 1
        assert traces["suggestions"]["shown"] == 1
        assert traces["remote_and_sandbox"]["remote_connects"] == 1
        assert traces["remote_and_sandbox"]["remote_failures"] == 0
        assert rsi["sessions_scanned"] == 1


def test_real_rsi_shape_and_cost_coverage_no_dynamic_labels() -> None:
    result = project_rsi_stats_only(
        {
            "failure_registry": [
                {
                    "rule_id": "R13B_ROLLING_TOOL_FOLD",
                    "severity": "low",
                    "review_status": "unreviewed",
                    "occurrences": 3,
                    "affected_sessions": 1,
                },
                {"rule_id": "R99_SECRET_IDENTIFIER", "severity": "high", "occurrences": 9},
            ],
            "cost_leaderboard": {
                "items": [
                    {
                        "primary_cause": "compaction_churn",
                        "uncached_input_tokens": 100,
                        "output_tokens": 50,
                        "affected_tasks": 1,
                        "duration_ms_total": 200,
                        "requests": 1,
                        "task_ids": ["private-task-id"],
                    },
                    {"primary_cause": "secret-category", "uncached_input_tokens": 15},
                ],
                "has_more": True,
            },
        }
    )
    assert result["registry"][0]["rule"] == "R13B_ROLLING_TOOL_FOLD"
    assert result["registry"][0]["severity"] == "low"
    assert result["omitted_rules"] == 1
    assert result["cost_leaderboard"][0]["task_count"] == 1
    assert result["cost_leaderboard"][1]["category"] == "unattributed"
    assert result["cost_leaderboard_partial"] is True
    assert all(
        x not in json.dumps(result)
        for x in ("private-task-id", "secret-category", "SECRET_IDENTIFIER")
    )

    cost = project_cost_stats_only(
        {
            "tokens_and_cost": {
                "by_model": {
                    "private-model": {
                        "calls": 3,
                        "measured": 2,
                        "cost": {"total_cost": 1.5, "currency": "USD"},
                    }
                },
                "aux_by_model": {
                    "private-aux-model": {
                        "calls": 1,
                        "measured": 1,
                        "cost": {"total_cost": 0.5, "currency": "USD"},
                    }
                },
            }
        }
    )
    assert cost["known_cost_usd"] == 2 and cost["cost_coverage"] == "partial"
    assert cost["priced_calls"] == 3 and cost["unpriced_calls"] == 1
    assert "private" not in json.dumps(cost)
    assert project_cost_stats_only({})["cost_coverage"] == "unknown"
    assert project_choices_stats_only([{"similarity": 10**1000}])["avg_similarity"] is None


def test_scoped_cost_opt_in_and_aux_budget(tmp_path, monkeypatch):
    from xsgent.agent import magpie_prices
    from xsgent.app.audit.scoped_export import ExportLimitError, ExportSelectionError
    from xsgent.config import ModelPrice

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    sid = store.create(ws).id
    at = "2026-12-29T10:00:00Z"
    model = "synthetic-private-model"
    usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    with store.path_for(sid).open("a", encoding="utf-8") as fh:
        for ev in (
            {
                "type": "llm/call",
                "at": at,
                "model": model,
                "usage": usage,
                "request_id": "synthetic-request",
                "purpose": "main",
            },
            {"type": "usage", "at": at, "purpose": "main", **usage},
        ):
            fh.write(json.dumps(ev) + "\n")
    calls = []

    def fake_prices():
        calls.append(True)
        return {model: ModelPrice(model=model, input_per_million=1.0, output_per_million=2.0)}

    monkeypatch.setattr(magpie_prices, "magpie_prices", fake_prices)
    for include in (False, True):
        result = build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sid], include_cost=include),
            out_path=tmp_path / f"cost-{include}.zip",
            rules_config=RedactRulesConfig(),
        )
        assert result.output_path is not None
        with zipfile.ZipFile(result.output_path) as zf:
            summary = json.loads(zf.read("summary/audit-multi.json"))
            rsi = json.loads(zf.read("summary/rsi.json"))
            assert rsi["cost_leaderboard"][0]["uncached_input_tokens"] == 100
            if include:
                assert summary["cost"]["coverage"] == "complete"
                assert summary["cost"]["known_cost_usd"] == pytest.approx(0.0002)
            else:
                assert "cost" not in summary and "cost" not in summary["sessions"][0]
                assert summary["coverage"]["cost"] == "omitted"
                assert not calls
            assert model.encode() not in b"".join(zf.read(n) for n in zf.namelist())
    assert len(calls) == 1

    log = choice_history_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b'{"type":"user/choice"}')  # incomplete tail
    with pytest.raises(ExportSelectionError):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sid]),
            out_path=tmp_path / "bad.zip",
            rules_config=RedactRulesConfig(),
        )
    log.write_bytes(b" " * 4096 + b"\n")
    with pytest.raises(ExportLimitError):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sid], max_read_bytes=store.logical_size(sid) + 1024),
            out_path=tmp_path / "limit.zip",
            rules_config=RedactRulesConfig(),
        )
    assert not (tmp_path / "bad.zip").exists()
    assert not (tmp_path / "limit.zip").exists()
