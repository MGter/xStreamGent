"""C-E1-C (PR C) 回归测试：证据诊断原因码、logical_stream 归类与零泄露金丝雀。"""

from __future__ import annotations

import json
from typing import Any

from xsgent.app.audit.profiling import (
    DIAGNOSTIC_REASON_CODES,
    SPAN_CATEGORIES,
    build_sanitized_evidence_pack,
    classify_attempt_diagnostics,
    find_evidence_pack_leaks,
    profile_execution_spans,
)


def test_logical_stream_in_span_categories_and_profiled_outside_other() -> None:
    assert "logical_stream" in SPAN_CATEGORIES
    assert len(SPAN_CATEGORIES) == len(set(SPAN_CATEGORIES)), "SPAN_CATEGORIES 不得重复"

    spans = [
        {
            "kind": "budget_wait",
            "unit_id": "main",
            "start_ms": 0.0,
            "end_ms": 0.5,
            "outcome": "settled",
        },
        {
            "kind": "logical_stream",
            "unit_id": "main",
            "start_ms": 1.0,
            "end_ms": 1201.0,
            "outcome": "settled",
        },
        {
            "kind": "tool",
            "unit_id": "main",
            "start_ms": 1201.0,
            "end_ms": 1301.0,
            "outcome": "settled",
        },
    ]
    summary = profile_execution_spans(spans)
    assert summary["phases"]["logical_stream"]["wall_time_ms"] == 1200.0
    assert summary["phases"]["logical_stream"]["busy_time_ms"] == 1200.0
    assert summary["phases"].get("other", {}).get("wall_time_ms", 0.0) == 0.0


def test_classify_attempt_diagnostics_covers_controlled_vocabulary_only() -> None:
    # 1. 合成 AGENTS.md 白名单污染回归
    bootstrap_rec = {
        "check_output": "FAIL: 存在白名单外的新增文件：AGENTS.md",
        "strategy_observed": {"telemetry_status": "known"},
    }
    assert classify_attempt_diagnostics(bootstrap_rec, strategy="single") == ["bootstrap_conflict"]

    # 2. 合成 verifier 缺失回执回归
    missing_receipt_rec = {
        "check_output": "PASS",
        "strategy_observed": {
            "telemetry_status": "known",
            "verifiers_spawned": 1,
            "verified_check_receipts": 0,
            "valid_approvals": 1,
            "unverified_reasons": ["missing_check_evidence"],
        },
    }
    assert classify_attempt_diagnostics(missing_receipt_rec, strategy="swarm_verified") == [
        "receipt_unavailable"
    ]

    # 3. 仅查询 / 零测试 / 版本变化 / 遥测不可用
    assert classify_attempt_diagnostics(
        {
            "strategy_observed": {
                "telemetry_status": "known",
                "verifiers_spawned": 1,
                "verified_check_receipts": 0,
                "test_query_only": True,
            }
        },
        strategy="swarm_verified",
    ) == ["test_query_only"]

    assert classify_attempt_diagnostics(
        {
            "strategy_observed": {
                "telemetry_status": "known",
                "verifiers_spawned": 1,
                "verified_check_receipts": 0,
                "no_test_executed": True,
            }
        },
        strategy="swarm_verified",
    ) == ["no_test_executed"]

    assert classify_attempt_diagnostics(
        {
            "strategy_observed": {
                "telemetry_status": "known",
                "verifiers_spawned": 1,
                "verified_check_receipts": 0,
                "unverified_reasons": ["stale_workspace_revision"],
            }
        },
        strategy="swarm_verified",
    ) == ["revision_changed"]

    assert classify_attempt_diagnostics(
        {"strategy_observed": {"telemetry_status": "unknown"}},
        strategy="swarm_verified",
    ) == ["receipt_unavailable"]

    # 4. 自由文本诊断值必须被过滤掉，不能透出原始字符串
    filtered = classify_attempt_diagnostics(
        {
            "diagnostic_reasons": [
                "bootstrap_conflict",
                "/Users/alice/secret/file.cpp",
                "sk-1234567890abcdef",
            ],
            "strategy_observed": {"telemetry_status": "known"},
        },
        strategy="single",
    )
    assert filtered == ["bootstrap_conflict"]
    assert set(filtered).issubset(DIAGNOSTIC_REASON_CODES)


def test_sanitized_evidence_pack_decouples_verdict_fields_and_blocks_leaks() -> None:
    report: dict[str, Any] = {
        "mode": "live",
        "fingerprint": {"task_set_hash": "0123456789abcdef"},
        "results_by_strategy": {
            "single": [
                {
                    "task": "cpp-config-crlf",
                    "attempt": 1,
                    "passed": False,
                    "execution_ok": True,
                    "verification_ok": False,
                    "strategy_adhered": True,
                    "check_output": (
                        "FAIL: 存在白名单外的新增文件：AGENTS.md "
                        "at /Users/alice/private/repo https://internal.example.com/hook "
                        "Bearer secret_token_value_12345"
                    ),
                    "strategy_observed": {"telemetry_status": "known"},
                    "duration_s": 12.3,
                    "usage_verified": True,
                    "cost_complete": True,
                    "cost_usd": 0.02,
                    "tokens": {"total_tokens": 1200},
                }
            ],
            "swarm_verified": [
                {
                    "task": "cpp-config-crlf",
                    "attempt": 1,
                    "passed": False,
                    "execution_ok": True,
                    "verification_ok": False,
                    "strategy_adhered": False,
                    "check_output": "FAIL: 存在白名单外的新增文件：AGENTS.md (sk-abcdef1234567890)",
                    "strategy_observed": {
                        "telemetry_status": "known",
                        "verifiers_spawned": 1,
                        "verified_check_receipts": 0,
                        "unverified_reviews": 1,
                        "unverified_reasons": ["missing_check_evidence"],
                    },
                    "duration_s": 34.5,
                    "usage_verified": True,
                    "cost_complete": True,
                    "cost_usd": 0.08,
                    "tokens": {"total_tokens": 4200},
                }
            ],
        },
        "summary_by_strategy": {},
    }

    pack = build_sanitized_evidence_pack(report, allowed_task_ids=["cpp-config-crlf"])
    assert find_evidence_pack_leaks(pack) == []

    serialized = json.dumps(pack, ensure_ascii=False)
    for canary in (
        "/Users/alice",
        "internal.example.com",
        "sk-abcdef1234567890",
        "secret_token_value_12345",
        "AGENTS.md",
    ):
        assert canary not in serialized, f"脱敏证据包不得泄露敏感/原始金丝雀: {canary}"

    by_strat = {att["strategy"]: att for att in pack["attempts"]}
    assert by_strat["single"]["task_passed"] is False
    assert by_strat["single"]["execution_ok"] is True
    assert by_strat["single"]["strategy_adhered"] is True
    assert by_strat["single"]["evidence_available"] is True
    assert by_strat["single"]["diagnostic_reasons"] == ["bootstrap_conflict"]

    assert by_strat["swarm_verified"]["task_passed"] is False
    assert by_strat["swarm_verified"]["execution_ok"] is True
    assert by_strat["swarm_verified"]["strategy_adhered"] is False
    assert by_strat["swarm_verified"]["evidence_available"] is True
    assert by_strat["swarm_verified"]["diagnostic_reasons"] == [
        "bootstrap_conflict",
        "receipt_unavailable",
        "strategy_not_adhered",
    ]


def test_sanitized_evidence_pack_distinguishes_false_true_and_unknown_adherence() -> None:
    records = [
        {
            "task": "cpp-config-crlf",
            "attempt": index,
            "passed": True,
            "execution_ok": True,
            "verification_ok": True,
            "strategy_adhered": adhered,
            "strategy_observed": {"telemetry_status": "known"},
        }
        for index, adhered in enumerate((False, True, None), start=1)
    ]
    missing_adherence = records[2].copy()
    missing_adherence.pop("strategy_adhered")
    missing_adherence["attempt"] = 4
    records.append(missing_adherence)
    pack = build_sanitized_evidence_pack(
        {"mode": "live", "results_by_strategy": {"single": records}},
        allowed_task_ids=["cpp-config-crlf"],
    )
    assert find_evidence_pack_leaks(pack) == []
    attempts = pack["attempts"]
    assert [att["strategy_adhered"] for att in attempts] == [False, True, None, None]
    assert [att["diagnostic_reasons"] for att in attempts] == [
        ["strategy_not_adhered"], [], [], []
    ]
    assert all(att["task_passed"] is True for att in attempts)
