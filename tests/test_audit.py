"""设计 0010 会话遥测、审计导出、分级脱敏、审核规则、图表与 RSI 闭环测试。"""

from __future__ import annotations

import json
import os
import tarfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from xsgent.agent.approval import ApprovalService
from xsgent.agent.experts import AgentFeatures, ExpertSpec
from xsgent.agent.loop import Agent
from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import (
    ReasonCode,
    ToolStatus,
    TurnAccumulator,
    allocate_proportional_ms,
    classify_tool_error_text,
    extract_command_prefix,
    latency_histogram,
    summarize_percentiles,
)
from xsgent.agent.tools import Tool, ToolContext, build_default_registry
from xsgent.app.audit import (
    append_review_entry,
    build_multi_session_audit,
    build_rsi_report,
    build_session_audit,
    dry_run_scan,
    evaluate_findings,
    export_session_audit,
    format_audit_text,
    format_rsi_markdown,
    generate_eval_skeleton,
    load_review,
    redact_text,
    render_audit_html,
    render_multi_html,
)
from xsgent.cli import main, skill_command
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


class _ScriptedLLM:
    def __init__(self, turns: list[tuple[AssistantTurn, TokenUsage | None]]) -> None:
        self._turns = list(turns)

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None, **kwargs: Any
    ) -> AsyncIterator[Any]:
        del messages, tools, kwargs
        turn, usage = self._turns.pop(0)
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn=turn, usage=usage)

    async def aclose(self) -> None:
        pass


def test_allocate_proportional_ms_exact_conservation() -> None:
    """并发批次分摊使用最大余数法，总和严格等于批次墙钟。"""
    out = allocate_proportional_ms(1000, [1, 1, 1])
    assert sum(out) == 1000
    assert sorted(out) == [333, 333, 334]
    assert allocate_proportional_ms(500, [0, 0]) == [250, 250]
    assert allocate_proportional_ms(100, []) == []


def test_turn_accumulator_mece_timing() -> None:
    """active + approval_wait 严格等于 wall。"""
    acc = TurnAccumulator(
        turn_id="trn_001",
        trigger="user",
        agent="main",
        model="m1",
        reasoning_effort="high",
    )
    acc.approval_wait_ms = 300
    acc.add_llm(duration_ms=400, ttft_ms=100, reasoning_ms=150, generation_ms=150)
    acc.add_tool_batch(200, [("reading", 180), ("searching", 180)])
    acc.add_harness("compaction", 50)
    timing = acc.timing_dict(wall_ms=1000)
    assert timing["wall"] == 1000
    assert timing["approval_wait"] == 300
    assert timing["active"] == 700
    assert timing["tool_wall"] == 200
    assert timing["tool_cumulative"] == 360
    assert timing["tool_by_activity"]["reading"] == 100
    assert timing["tool_by_activity"]["searching"] == 100
    assert timing["harness_total"] == 50


def test_command_prefix_and_error_classification() -> None:
    assert extract_command_prefix("cd build && uv run pytest tests/ -q") == "uv run pytest"
    assert extract_command_prefix("FOO=1 cmake --build . | tee log") == "cmake --build"
    assert extract_command_prefix("python3 -m pytest") == "python3 -m pytest"

    assert classify_tool_error_text("run_command", "错误：命令执行超时（10 秒），已终止") == (
        ToolStatus.TIMEOUT,
        ReasonCode.COMMAND_TIMEOUT,
    )
    assert classify_tool_error_text("edit_file", "错误：在 a.py 里没有找到 old_string。") == (
        ToolStatus.FAILED,
        ReasonCode.EDIT_NOT_FOUND,
    )
    assert classify_tool_error_text("run_command", "错误：退出码：2\nboom") == (
        ToolStatus.FAILED,
        ReasonCode.NONZERO_EXIT,
    )

    pct = summarize_percentiles([10, 20, 30, 40, 50])
    assert pct["min"] == 10 and pct["p50"] == 30 and pct["max"] == 50
    hist = latency_histogram([50, 500, 2000, 10000, 60000, 200000])
    assert all(v == 1 for v in hist.values())


async def test_agent_emits_structured_telemetry_and_skill_channels(tmp_path: Path) -> None:
    """Agent 回合完整写入 turn/llm/tool/context/skill 遥测事件，并正确标记非零退出。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    skill_dir = tmp_path / ".xsgent" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\nname: demo-skill\ndescription: demo desc\n---\nbody\n", encoding="utf-8"
    )

    # 通过 slash_command 记录
    q = skill_command("/demo-skill", "do it", tmp_path, session=session)
    assert q is not None

    registry = build_default_registry(tmp_path, confine_to_root=False)
    # 模拟 skill 工具 + read_file 直读 + 非零退出 run_command
    from pydantic import BaseModel

    class _NoopArgs(BaseModel):
        name: str

    async def _skill_handler(args: _NoopArgs, ctx: ToolContext) -> str:
        if ctx.telemetry is not None:
            ctx.telemetry.skill_used = {
                "skill_name": args.name,
                "source": "project",
                "body_chars": 10,
                "ok": True,
                "error": None,
            }
        return "loaded"

    registry.register(Tool("skill", "load skill", _NoopArgs, _skill_handler, read_only=True))
    features = AgentFeatures(
        experts={
            "exp": ExpertSpec(name="exp", title="Exp", description="d", skills=("demo-skill",))
        },
        skill_loader=lambda n: "body" if n == "demo-skill" else None,
        skill_catalog=({"name": "demo-skill", "source": "project", "desc_tokens": 5},),
        skill_paths={str(skill_md.resolve()): ("demo-skill", "project")},
    )
    llm = _ScriptedLLM(
        [
            (
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="skill", arguments='{"name": "demo-skill"}'),
                        ToolCall(
                            id="c2",
                            name="read_file",
                            arguments=json.dumps({"path": str(skill_md)}),
                        ),
                        ToolCall(
                            id="c3",
                            name="run_command",
                            arguments='{"command": "python3 -c \\"import sys; sys.exit(3)\\""}',
                        ),
                    ],
                ),
                TokenUsage(
                    prompt_tokens=100, completion_tokens=20, total_tokens=120, cached_tokens=60
                ),
            ),
            (
                AssistantTurn(content="done"),
                TokenUsage(
                    prompt_tokens=150, completion_tokens=10, total_tokens=160, cached_tokens=100
                ),
            ),
        ]
    )
    agent = Agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        features=features,
        model="test-model",
    )
    session.set_permission("danger-full-access")
    answer = await agent.run(session, "hello")
    assert answer == "done"

    audit = build_session_audit(store, session.id)
    assert audit["data_completeness"] == "full"
    assert audit["timing"]["active_ms"] is not None
    assert audit["commands"]["total"] == 1
    assert audit["commands"]["failed"] == 1
    assert audit["commands"]["by_exit_code"] == {"3": 1}
    assert audit["commands"]["by_reason_code"] == {"NONZERO_EXIT": 1}
    assert audit["skills"]["by_channel"]["slash_command"] == 1
    assert audit["skills"]["by_channel"]["tool_call"] == 1
    assert audit["skills"]["by_channel"]["direct_file_read"] == 1
    assert audit["context_and_cache"]["cache_hit_rate"] == 0.64

    # 验证导出 JSON / MD / HTML / Bundle 以及字符图表
    txt = format_audit_text(audit, full=True)
    assert "整体时间分布" in txt and "demo-skill" in txt
    html_out = render_audit_html(audit)
    assert "https://" not in html_out
    assert "http://" not in html_out.replace("http://www.w3.org/2000/svg", "")
    assert "<script src=" not in html_out and "<link href=" not in html_out
    assert "C2 整体运行时间分布" in html_out

    for fmt in ("json", "md", "html", "bundle"):
        out_file = tmp_path / f"exp.{'tar.gz' if fmt == 'bundle' else fmt}"
        res = export_session_audit(store, session.id, fmt=fmt, out_path=out_file)
        assert not res["dry_run"] and out_file.is_file()
        if fmt == "bundle":
            with tarfile.open(out_file, "r:gz") as tf:
                names = set(tf.getnames())
                assert {"manifest.json", "audit.json", "audit.md", "audit.html"} <= names
                assert f"sessions/{session.id}.jsonl" in names


def test_redaction_and_dry_run_never_echo_secrets(tmp_path: Path) -> None:
    secret = "sk-TOPSECRETVALUE99999"
    cfg = tmp_path / "audit_redact.toml"
    cfg.write_text('terms = ["ProjectAtlas"]\n', encoding="utf-8")
    from xsgent.app.audit.redact import load_custom_redact_patterns

    custom = load_custom_redact_patterns(cfg)
    raw = {
        "cmd": f"export API_KEY={secret} && curl http://10.20.30.40/api",
        "path": "/home/alice/repo/src/a.py",
        "writer": "tui@mysecretbox:12345",
        "note": "Working on ProjectAtlas",
    }
    report = dry_run_scan(
        raw,
        profile="strict",
        workspace="/home/alice/repo",
        home="/home/alice",
        custom_patterns=custom,
    )
    rep_json = json.dumps(report.to_dict(), ensure_ascii=False)
    assert secret not in rep_json
    assert "ProjectAtlas" not in rep_json
    assert report.hits >= 4

    cleaned = redact_text(
        raw["cmd"] + " " + raw["writer"] + " " + raw["note"],
        profile="strict",
        workspace="/home/alice/repo",
        home="/home/alice",
        custom_patterns=custom,
    )
    assert secret not in cleaned
    assert "10.20.30.40" not in cleaned
    assert "mysecretbox" not in cleaned
    assert "ProjectAtlas" not in cleaned


def test_legacy_session_and_runtime_log_correlation(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    # 写入老格式消息与 usage（无 turn/completed / tool/executed）
    path = store.path_for(session.id)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "legacy_1",
                                "type": "function",
                                "function": {
                                    "name": "run_command",
                                    "arguments": '{"command": "pytest -q"}',
                                },
                            }
                        ],
                    },
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": "tool",
                        "tool_call_id": "legacy_1",
                        "content": "退出码：1\n1 failed",
                    },
                }
            )
            + "\n"
        )
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "xsgent.log").write_text(
        f"2026-12-23 09:00:00.000 INFO [xsgent.agent.loop] "
        f"回合结束 session={session.id} 耗时4.50s 回答10字 累计tokens=0\n",
        encoding="utf-8",
    )

    legacy = build_session_audit(store, session.id)
    assert legacy["data_completeness"] == "partial (legacy)"
    assert legacy["timing"]["active_ms"] is None
    assert legacy["commands"]["failed"] == 1

    corr = build_session_audit(store, session.id, correlate_runtime_log=True, log_dir=log_dir)
    assert corr["runtime_log_correlated"] is True
    assert corr["timing"]["active_ms"] == 4500


def test_sensors_review_rsi_to_eval_and_cli(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "fix build for API_KEY=abc12345secret"})
    # 造一个触发多条规则的伪审计文档验证 R01–R12
    fake_audit: dict[str, Any] = {
        "commands": {
            "records": [
                {
                    "call_id": "1",
                    "command_prefix": "cmake --build",
                    "status": "failed",
                    "timed_out": False,
                    "exec_ms": 1000,
                    "timeout_seconds": 120,
                },
                {
                    "call_id": "2",
                    "command_prefix": "cmake --build",
                    "status": "failed",
                    "timed_out": False,
                    "exec_ms": 1000,
                    "timeout_seconds": 120,
                },
                {
                    "call_id": "3",
                    "command_prefix": "cmake --build",
                    "status": "timeout",
                    "timed_out": True,
                    "exec_ms": 120000,
                    "timeout_seconds": 120,
                },
            ],
            "compaction_stats": {"by_pack": {"compile-log": {"count": 2, "recalled": 2}}},
        },
        "tools": {
            "by_tool": [{"tool": "edit_file", "calls": 5, "errors": 2, "max_output_chars": 15000}],
            "by_reason_code": {"EDIT_NOT_FOUND": 2, "SANDBOX_DENIED": 2},
            "repeat_warnings": 1,
            "repeat_stops": 0,
        },
        "timing": {"turn_wall_ms": 10000, "approval_wait_ms": 4000},
        "context_and_cache": {
            "cache_hit_rate": 0.2,
            "prefix_breaks": [{"sections": ["Env"]}, {"sections": ["MCP"]}],
            "compactions": [{}, {}, {}],
        },
        "subagents": {"summary": {"completed": 0, "failed": 1, "timeout": 0}},
        "skills": {"unused_exposed": ["s1", "s2", "s3"]},
        "mcp": {
            "unused_servers": ["m1"],
            "servers": [{"name": "m1", "schema_tokens": 1200}],
            "total_schema_tokens_avg": 1200,
            "total_instructions_tokens_avg": 0,
        },
        "tokens_and_cost": {"by_purpose": {"main": {"calls": 6}}},
    }
    diag = evaluate_findings(fake_audit)
    rule_ids = {f["rule_id"] for f in diag["findings"]}
    assert {
        "R01_CMD_TIMEOUT",
        "R02_CMD_RETRY_LOOP",
        "R03_REPEAT_GUARD",
        "R04_EDIT_FRICTION",
        "R05_SANDBOX_FRICTION",
        "R06_CACHE_THRASHING",
        "R07_SPILL_RECALL_HIGH",
        "R08_COMPACTION_CHURN",
        "R09_DEAD_CONTEXT_TAX",
        "R10_SUBAGENT_NEG_ROI",
        "R11_TOOL_OUTPUT_BLOAT",
        "R12_APPROVAL_BOTTLENECK",
    } <= rule_ids
    assert 0 <= diag["health_score"] < 100

    # review 留痕不污染原 .jsonl
    jsonl_before = store.path_for(session.id).read_text(encoding="utf-8")
    append_review_entry(store, session.id, verdict="flagged", note="need fix", tags=["build"])
    assert load_review(store, session.id)["status"] == "flagged"
    assert store.path_for(session.id).read_text(encoding="utf-8") == jsonl_before

    # RSI + multi + HTML
    rsi = build_rsi_report(store, since_days=30)
    assert rsi["sessions_scanned"] == 1
    assert "Failure Registry" in format_rsi_markdown(rsi)
    multi = build_multi_session_audit(store, since_days=30)
    assert "T1 每日趋势" in render_multi_html(multi)

    # to-eval
    ev_res = generate_eval_skeleton(
        store, session.id, name="Fix Build Case", out_root=tmp_path / "evals_out"
    )
    assert ev_res["written"] is True
    task_toml = (Path(ev_res["task_dir"]) / "task.toml").read_text(encoding="utf-8")
    assert "abc12345secret" not in task_toml

    # CLI 烟雾测试
    runner = CliRunner()
    res_stats = runner.invoke(main, ["audit", "stats", session.id])
    assert res_stats.exit_code == 0 and "会话审计" in res_stats.output
    res_dry = runner.invoke(main, ["audit", "export", session.id, "--dry-run"])
    assert res_dry.exit_code == 0 and "profile" in res_dry.output
    res_rsi = runner.invoke(main, ["audit", "rsi", "--since", "all"])
    assert res_rsi.exit_code == 0 and "Failure Registry" in res_rsi.output


def test_cache_scope_and_cold_starts(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    def call(turn: str, model: str, cached: int) -> None:
        session.record_usage(
            TokenUsage(
                prompt_tokens=2000, cached_tokens=cached, completion_tokens=1, total_tokens=2001
            )
        )
        session.record_telemetry(
            "llm/call",
            {
                "turn_id": turn,
                "model": model,
                "prefix_changed": True,
                "usage": {"prompt_tokens": 2000, "cached_tokens": cached},
            },
        )

    def check(expected: int) -> dict[str, Any]:
        doc = build_session_audit(store, session.id)
        rows = [f for f in doc["diagnostics"]["findings"] if f["rule_id"].startswith("R06")]
        assert [f["count"] for f in rows] == ([expected] if expected else [])
        return doc["context_and_cache"]

    for i in range(6):
        call(str(i), "a", 1900)
    ctx = check(0)
    assert ctx["cache_hit_rate"] == 0.95
    assert [b["scope"] for b in ctx["prefix_breaks"]] == ["unknown"] + ["cross_turn"] * 5
    call("6", "b", 0)
    call("7", "b", 0)
    assert len(check(0)["same_model_cold_starts"]) == 1
    call("8", "b", 0)
    check(2)
    session = store.create(tmp_path)
    for _ in range(3):
        call("one", "a", 1900)
    check(2)


def test_legacy_prefix_multi_edit_and_unused_mcp_cost() -> None:
    idle = {"name": "idle", "schema_tokens": 799, "instructions_tokens": 0}
    doc: dict[str, Any] = {
        "tools": {"by_tool": [{"tool": "multi_edit", "calls": 3, "errors": 1}]},
        "tokens_and_cost": {"by_purpose": {"main": {"calls": 5}}},
        "context_and_cache": {"cache_hit_rate": 0.95, "prefix_breaks": [{}, {}]},
        "skills": {"unused_exposed": ["a", "b", "c"]},
        "mcp": {
            "servers": [idle, {"name": "busy", "calls": 1, "schema_tokens": 5000}],
            "unused_servers": ["idle"],
            "total_schema_tokens_avg": 5799,
        },
    }
    assert [f["rule_id"] for f in evaluate_findings(doc)["findings"]] == ["R04_EDIT_FRICTION"]
    idle["instructions_tokens"] = 1
    rows = [f for f in evaluate_findings(doc)["findings"] if f["rule_id"].startswith("R09")]
    assert [f["evidence_refs"] for f in rows] == [["idle"]]


def test_skill_window_and_registry(tmp_path: Path) -> None:
    from xsgent.app.audit.sensors import evaluate_skill_window

    small = {"exposed": [{"name": "small", "desc_tokens": 299}]}
    assert not evaluate_skill_window([small] * 30)
    store = SessionStore(tmp_path / "sessions")
    store_epoch = int(time.time()) - 60
    for index in range(31):
        session = store.create(tmp_path)
        session.record_telemetry(
            "context/snapshot", {"exposed_skills": [{"name": "large", "desc_tokens": 300}]}
        )
        if index == 0:
            session.record_telemetry("skill/used", {"skill_name": "large"})
        os.utime(store.path_for(session.id), (store_epoch + index, store_epoch + index))
        if index in (28, 29):
            assert not build_multi_session_audit(store)["cross_session_findings"]
    multi = build_multi_session_audit(store)
    assert multi["cross_session_findings"][0]["evidence_refs"] == ["large"]
    assert multi["top_rules"]["R09_DEAD_CONTEXT_TAX"] == 1
    rows = build_rsi_report(store)["failure_registry"]
    assert [row["affected_sessions"] for row in rows if row["rsi_class"] == "B-skill"] == [30]


def test_missing_cache_counts_are_unknown(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    for _ in range(5):
        session.record_telemetry("usage", {"prompt_tokens": 2000})
        session.record_telemetry("llm/call", {"prefix_changed": True})
    doc = build_session_audit(store, session.id)
    assert doc["context_and_cache"]["cache_hit_rate"] is None
    assert not any(f["rule_id"].startswith("R06") for f in doc["diagnostics"]["findings"])
