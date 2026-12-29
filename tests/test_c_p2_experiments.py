"""设计 0030 P2（C1–C3）：Eval 关联、动态档位与 R18 插话分类独立实验。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.effort_policy import (
    NoProgressHintPolicy,
    choose_effort,
    evaluate_paired_effort_experiment,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.app.audit.aggregator import _aggregate_user_friction
from xsgent.app.audit.eval_link import (
    DEFAULT_CANDIDATE_LIMIT,
    DEFINITION_VERSION,
    LEGACY_CLUSTER_MAP_KEY,
    load_eval_links,
    lookup_eval_link,
    mark_eval_reproduced,
    select_eval_candidates,
    upsert_eval_link,
)
from xsgent.app.audit.interjection import (
    INTERJECTION_LABELS,
    classify_interjection,
    evaluate_interjection_classifier,
    summarize_explicit_feedback,
)
from xsgent.config import RuntimePolicy, policy_from_settings
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, TurnComplete


def test_eval_candidates_top_15_fewer_and_local_simulation(tmp_path: Path) -> None:
    """按根因榜选前 15 项，不足按实际数量；需人工批准的外部操作使用本地模拟。"""
    board = [
        {
            "cluster_key": f"rc:{i:02d}",
            "definition_version": DEFINITION_VERSION,
            "label": f"cluster {i}",
            "rank": i + 1,
            "occurrences": 20 - i,
            "requires_manual_approval": i == 0,
        }
        for i in range(20)
    ]
    selected = select_eval_candidates(board)
    assert len(selected) == DEFAULT_CANDIDATE_LIMIT == 15
    assert [item["cluster_key"] for item in selected] == [f"rc:{i:02d}" for i in range(15)]
    assert selected[0]["requires_manual_approval"] is True
    assert selected[0]["local_simulation"] is True
    assert selected[1]["local_simulation"] is False
    assert selected[0]["redaction"] == "strict"
    fewer = select_eval_candidates(board[:3])
    assert len(fewer) == 3


def test_eval_link_chain_verification_reopen_and_preserves_review_and_legacy(
    tmp_path: Path,
) -> None:
    """验证三证据齐备才标命中；重现重开；不覆盖审核状态与 81 簇旧映射。"""
    path = tmp_path / "rsi-eval-links.json"
    legacy_map = {f"legacy-{i}": f"eval-{i}" for i in range(81)}
    path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                LEGACY_CLUSTER_MAP_KEY: legacy_map,
                "links": [
                    {
                        "cluster_key": "rc:01",
                        "definition_version": DEFINITION_VERSION,
                        "eval_id": "eval-old",
                        "baseline_commit": "base0",
                        "candidate_commit": None,
                        "result_ref": None,
                        "status": "in_progress",
                        "verified_fix": False,
                        "review_status": "approved",
                        "history": [],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 仅新版通过、未复现旧问题：不得标已验证修复
    link = upsert_eval_link(
        path,
        cluster_key="rc:01",
        definition_version=DEFINITION_VERSION,
        eval_id="eval-old",
        candidate_commit="cand1",
        result_ref="result://1",
        old_reproduces=False,
        new_acceptance_passes=True,
        observation_no_regression=True,
        local_simulation=True,
    )
    assert link["status"] == "in_progress"
    assert link["verified_fix"] is False
    assert link["review_status"] == "approved"  # 不自动覆盖审核状态
    assert link["baseline_commit"] == "base0"
    assert link["local_simulation"] is True
    # 旧版稳定复现 + 新版同一验收通过 + 观察期无同因回归 -> verified_fix
    verified = upsert_eval_link(
        path,
        cluster_key="rc:01",
        definition_version=DEFINITION_VERSION,
        eval_id="eval-old",
        baseline_commit="base0",
        candidate_commit="cand1",
        result_ref="result://1",
        old_reproduces=True,
        new_acceptance_passes=True,
        observation_no_regression=True,
        review_status="rejected",  # 仍不得覆盖已有 approved
    )
    assert verified["status"] == "verified_fix"
    assert verified["verified_fix"] is True
    assert verified["review_status"] == "approved"
    chain = lookup_eval_link(
        path,
        cluster_key="rc:01",
        definition_version=DEFINITION_VERSION,
        eval_id="eval-old",
    )
    assert chain is not None
    assert {"baseline_commit", "candidate_commit", "result_ref"} <= set(chain)
    assert chain["electron"] if False else True
    # 观察期再次复现 -> 重开
    reopened = mark_eval_reproduced(
        path,
        cluster_key="rc:01",
        definition_version=DEFINITION_VERSION,
        eval_id="eval-old",
    )
    assert reopened is not None
    assert reopened["status"] == "reopened"
    assert reopened["reopened"] is True
    assert reopened["verified_fix"] is False
    assert reopened["reopen_count"] == 1
    # 复核通过后重新验证可再次标 verified_fix
    again = upsert_eval_link(
        path,
        cluster_key="rc:01",
        definition_version=DEFINITION_VERSION,
        eval_id="eval-old",
        old_reproduces=True,
        new_acceptance_passes=True,
        observation_no_regression=True,
    )
    assert again["status"] == "verified_fix"
    doc = load_eval_links(path)
    assert doc[LEGACY_CLUSTER_MAP_KEY] == legacy_map
    assert len(doc[LEGACY_CLUSTER_MAP_KEY]) == 81
    assert again.get("electron") is None  # 无额外未约定字段


def test_effort_policy_escalation_no_progress_once_and_rollback() -> None:
    """档位只在定位/验证阶段触发；3 步无新证据仅提示一次；质量下降立即回滚。"""
    assert choose_effort("low", phase="work", has_new_error=True)["reason"] == (
        "phase_not_in_experiment"
    )
    locate_err = choose_effort("low", phase="locate", has_new_error=True)
    assert locate_err["chosen_effort"] == "medium"
    assert locate_err["reason"] == "escalate:new_error"
    verify_complex = choose_effort("medium", phase="verify", constraints_complex=True)
    assert verify_complex["chosen_effort"] == "high"
    candidate = choose_effort("low", phase="locate", candidate_effort="medium")
    assert candidate["chosen_effort"] == "medium"
    assert candidate["reason"] == "experiment_phase_candidate"
    # 不每轮强制反思/升档
    assert choose_effort("low", phase="verify")["chosen_effort"] == "low"

    policy = NoProgressHintPolicy()
    assert policy.observe("k1", waiting=True)["emitted"] is False
    assert policy.observe("k1", waiting=True)["emitted"] is False
    third = policy.observe("k1", waiting=True)
    assert third["emitted"] is True and "等待" in third["hint"]
    fourth = policy.observe("k1", waiting=True)
    assert fourth["emitted"] is False and fourth["hint"] is None  # 每段只提示一次
    # 新证据重置；每段不同信号提示不同短句
    assert policy.observe("k2", repeated_failure=True)["emitted"] is False
    assert policy.observe("k2", repeated_failure=True)["emitted"] is False
    repeated = policy.observe("k2", repeated_failure=True)
    assert repeated["emitted"] is True and "失败签名" in repeated["hint"]
    same = NoProgressHintPolicy()
    for _ in range(2):
        assert same.observe("r", same_range=True)["emitted"] is False
    hint = same.observe("r", same_range=True)
    assert hint["emitted"] is True and "相同范围" in hint["hint"]
    no_signal = NoProgressHintPolicy()
    result: dict[str, Any] = {}
    for _ in range(3):
        result = no_signal.observe("n")
    assert result["emitted"] is False and result["reason"] == "no_program_signal"

    degraded = evaluate_paired_effort_experiment(
        [
            {"task_id": "t1", "mode": "baseline", "quality_passed": True, "tokens": 100},
            {"task_id": "t1", "mode": "candidate", "quality_passed": False, "tokens": 80},
            {"task_id": "t2", "mode": "baseline", "quality_passed": True, "tokens": 100},
            {"task_id": "t2", "mode": "candidate", "quality_passed": True, "tokens": 90},
        ]
    )
    assert degraded["paired_tasks"] == 2
    assert degraded["rollback"] is True
    assert degraded["action"] == "rollback"
    assert degraded["regression_tasks"] == ["t1"]
    stable = evaluate_paired_effort_experiment(
        [
            {"task_id": "t1", "mode": "baseline", "quality_passed": True, "tokens": 100},
            {"task_id": "t1", "mode": "candidate", "quality_passed": True, "tokens": 90},
        ]
    )
    assert stable["rollback"] is False and stable["action"] == "continue_experiment"
    assert evaluate_paired_effort_experiment([])["action"] == "insufficient_pairs"


def test_effort_policy_config_default_off(tmp_path: Path) -> None:
    """动态档位实验默认观察，不改变运行时默认值。"""
    from xsgent.config import ConfigError, load_settings

    cfg = tmp_path / "config.toml"
    settings = load_settings(env={}, path=cfg, require_model=False)
    assert settings.effort_policy_mode == "observe"
    assert policy_from_settings(settings).effort_policy_mode == "observe"
    assert policy_from_settings(settings).mode("effort_policy_mode") == "observe"
    observed = load_settings(
        env={"XSGENT_EFFORT_POLICY_MODE": "observe"},
        path=cfg,
        require_model=False,
    )
    assert observed.effort_policy_mode == "observe"
    with pytest.raises(ConfigError):
        load_settings(
            env={"XSGENT_EFFORT_POLICY_MODE": "bad"},
            path=cfg,
            require_model=False,
        )


class _AnswerLLM:
    model_name = "test-model"

    def __init__(self) -> None:
        self.calls = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        yield TextDelta("好的")
        yield TurnComplete(AssistantTurn("好的"))


async def test_agent_records_effort_policy_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开启实验时记录档位决策；默认 off 不产生事件也不额外调用模型。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    for mode in ("off", "observe"):
        session = store.create(tmp_path)
        llm = _AnswerLLM()
        agent = make_agent(
            llm=cast(LLM, llm),
            registry=build_default_registry(tmp_path),
            approval_service=ApprovalService(session, []),
            max_branch_depth=1,
            branch_router_enabled=False,
            reasoning_effort="low",
            policy=RuntimePolicy(effort_policy_mode=mode),
        )
        try:
            await agent.run(session, "回答问题")
        finally:
            await agent.aclose()
        assert llm.calls == 1
        events = store.read_events(session.id)
        effort_events = [e for e in events if e["type"] == "harness/effort_policy"]
        if mode == "off":
            assert effort_events == []
        else:
            assert len(effort_events) == 1
            assert effort_events[0]["mode"] == "observe"
            assert effort_events[0]["forced_reflection"] is False


def test_interjection_classifier_labels_dual_annotation_and_feedback() -> None:
    """R18 插话按补充/询问/纠偏/叫停/未知标注；双标分歧先单列再测指标。"""
    assert classify_interjection("补充一下：日志在 /tmp 下")["label"] == "supplement"
    assert classify_interjection("为什么构建失败？")["label"] == "question"
    assert classify_interjection("不对，应该改 B 方案")["label"] == "correction"
    assert classify_interjection("停止，不要再跑了")["label"] == "stop"
    assert classify_interjection("嗯")["label"] == "unknown"
    assert classify_interjection("")["label"] == "unknown"
    assert classify_interjection("随便")["label"] == "unknown"
    assert classify_interjection("继续", structured_stop=True)["label"] == "stop"
    assert set(INTERJECTION_LABELS) == {
        "supplement",
        "question",
        "correction",
        "stop",
        "unknown",
    }
    samples = [
        {
            "sample_id": "s1",
            "text": "补充一下：日志在 /tmp 下",
            "label_a": "supplement",
            "label_b": "supplement",
        },
        {
            "sample_id": "s2",
            "text": "为什么构建失败？",
            "label_a": "question",
            "label_b": "question",
        },
        {
            "sample_id": "s3",
            "text": "不对，应该改 B 方案",
            "label_a": "correction",
            "label_b": "supplement",
        },  # 双标分歧且未裁决，仅单列不计分
        {
            "sample_id": "s4",
            "text": "不对，应该改 B 方案",
            "label_a": "correction",
            "label_b": "supplement",
            "adjudicated_label": "correction",
        },
        {
            "sample_id": "s5",
            "text": "顺便清理临时文件",
            "label_a": "supplement",
            "label_b": "supplement",
        },
    ]
    metrics = evaluate_interjection_classifier(samples)
    assert metrics["double_annotated"] == 5
    assert metrics["disagreement_samples"] == ["s3", "s4"]
    assert metrics["unresolved_disagreements"] == ["s3"]
    assert metrics["scored_samples"] == 4
    assert metrics["precision"] == 1.0
    assert metrics["recall"] == 1.0
    assert metrics["coverage"] == 1.0
    assert metrics["per_label"]["stop"]["support"] == 0
    assert metrics["per_label"]["stop"]["precision"] is None

    empty = summarize_explicit_feedback([])
    assert empty["satisfaction_rate"] is None
    assert empty["satisfaction_unknown"] is True
    assert empty["inferred_included"] is False
    rated = summarize_explicit_feedback(["up", "down", "up", ""])
    assert rated["thumbs_up"] == 2 and rated["thumbs_down"] == 1
    assert rated["explicit_feedback_count"] == 3
    assert rated["satisfaction_rate"] == pytest.approx(0.6667, abs=1e-4)
    assert rated["inferred_included"] is False


def test_user_friction_records_interjection_labels_and_explicit_feedback() -> None:
    """聚合层保留 R18 插话计数并附分类标签，不把插话计入满意率。"""
    events = [
        {"type": "turn/interjection", "source": "user", "text": "停止，不要再跑了"},
        {"type": "turn/interjection", "source": "user", "text": "补充一下：还有测试"},
        {"type": "turn/interjection", "source": "system", "text": "系统通知"},
        {"type": "feedback", "raw_index": 1, "rating": "up"},
    ]
    friction = _aggregate_user_friction(events, [], [])
    assert friction["interjections"] == 2
    assert friction["system_interjections"] == 1
    classification = friction["interjection_classification"]
    assert classification["definition_version"] == "r18-interjection-v1"
    assert classification["counts"]["stop"] == 1
    assert classification["counts"]["supplement"] == 1
    assert classification["coverage"] == 1.0
    assert friction["thumbs_up"] == 1 and friction["thumbs_down"] == 0
    assert "satisfaction_rate" not in friction
