"""设计 0030 B2（P1-3a/P1-3b）：工具发现分组延迟暴露与交付验证门禁。"""

from __future__ import annotations

import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.mcp_discovery import (
    CALL,
    DEFERRED_TOOL_GROUPS,
    SEARCH,
    discovery_registry,
    resolve_mcp_call,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import ToolExecMeta
from xsgent.agent.tools import Tool, ToolContext, build_default_registry
from xsgent.agent.verification.gate import evaluate_delivery_gate
from xsgent.app.audit.verification import (
    aggregate_harness_metrics,
    replay_delivery_gates,
)
from xsgent.app.verification import record_verification_run
from xsgent.config import RuntimePolicy
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, ToolCall, TurnComplete


async def test_discovery_group_deferral_keeps_core_and_records_metrics(tmp_path: Path) -> None:
    """按组延迟暴露只隐藏选中组，核心工具常驻；记录首次输入/命中/额外往返/回退。"""
    base = build_default_registry(tmp_path)
    visible = discovery_registry(
        base,
        defer_builtin=False,
        defer_groups=("symbols",),
        experiment_metrics=True,
    )
    names = {t.name for t in visible.list_tools()}
    assert {"read_file", "edit_file", "grep", "glob", "run_command"} <= names
    assert {SEARCH, CALL} <= names
    assert not ({"outline", "read_symbol", "find_symbol"} & names)
    assert "calculate" in names and "ssh_exec" in names  # 未选中的组保持直接暴露
    assert DEFERRED_TOOL_GROUPS["symbols"] == {"outline", "read_symbol", "find_symbol"}

    meta = ToolExecMeta()
    await visible.execute(SEARCH, json.dumps({"query": "outline"}), telemetry=meta)
    assert meta.discovery is not None
    assert meta.discovery["deferred_builtin_hits"] == 1
    assert meta.discovery["first_input_chars"] == len("outline")
    assert meta.discovery["hit_rate"] > 0
    assert meta.discovery["extra_roundtrip"] is True
    assert meta.discovery["fallback"] is None

    meta_miss = ToolExecMeta()
    miss = json.loads(
        await visible.execute(
            SEARCH, json.dumps({"query": "no-such-tool-xyz"}), telemetry=meta_miss
        )
    )
    assert miss["total"] == 0 and miss["fallback"] == "original_exposure"
    assert meta_miss.discovery is not None
    assert meta_miss.discovery["fallback"] == "original_exposure"
    # 错误路由（CALL 指向核心工具）立即退回原暴露策略（原调用不变）
    invalid = ToolCall("bad", CALL, json.dumps({"name": "run_command", "arguments": {}}))
    assert resolve_mcp_call(base, invalid) == invalid


async def test_discovery_order_stable_and_new_capability_appended(tmp_path: Path) -> None:
    """一次会话搜索排序稳定；新增能力追加在已有顺序之后。"""
    registry = build_default_registry(tmp_path)

    async def noop(args: dict[str, Any], context: ToolContext) -> str:
        return "ok"

    for i in range(6):
        registry.register(Tool(f"mcp__demo__tool{i}", f"demo {i}", None, noop, source="mcp:demo"))
    first = discovery_registry(registry, defer_groups=())
    r1 = json.loads(await first.execute(SEARCH, json.dumps({"query": "", "limit": 5, "offset": 0})))
    r1b = json.loads(
        await first.execute(SEARCH, json.dumps({"query": "", "limit": 5, "offset": 0}))
    )
    assert [t["name"] for t in r1["tools"]] == [t["name"] for t in r1b["tools"]]
    registry.register(Tool("mcp__demo__extra", "新能力", None, noop, source="mcp:demo"))
    second = discovery_registry(registry, defer_groups=())
    r2 = json.loads(
        await second.execute(SEARCH, json.dumps({"query": "", "limit": 5, "offset": 5}))
    )
    first_names = [t["name"] for t in r1["tools"]]
    assert "mcp__demo__extra" in [t["name"] for t in r2["tools"]]
    assert [t["name"] for t in r2["tools"]][-1] == "mcp__demo__extra"
    assert first_names == [t["name"] for t in r1b["tools"]]


def test_delivery_gate_pure_rules() -> None:
    """门禁区分不适用场景、失败/运行中/旧报告/范围/版本/必跑项与诚实交付。"""
    pure = evaluate_delivery_gate(claim_kind="completion_claim", saw_edit=False, reports=[])
    assert pure["decision"] == "not_applicable" and pure["reasons"] == ["pure_qa"]
    docs = evaluate_delivery_gate(
        claim_kind="pass_claim", saw_edit=True, reports=[], changed_paths=["README.md"]
    )
    assert docs["decision"] == "not_applicable" and docs["reasons"] == ["docs_only"]
    skip = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[],
        changed_paths=["a.py"],
        explicit_skip_reason="用户明确要求不运行",
    )
    assert skip["reasons"] == ["user_explicit_skip"]
    none = evaluate_delivery_gate(
        claim_kind="pass_claim", saw_edit=True, reports=[], changed_paths=["a.py"]
    )
    assert none["decision"] == "block_success" and none["state"] == "unverified"
    assert "未验证" in none["honest_message"]
    running = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[{"report_id": "r1", "status": "running", "tool": "pytest"}],
        changed_paths=["a.py"],
        workspace_version="v1",
    )
    assert running["state"] == "running" and running["decision"] == "block_success"
    failed = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[
            {
                "report_id": "r2",
                "status": "failed",
                "tool": "pytest",
                "changed_files": ["a.py"],
                "workspace_version": "v1",
                "at": "2026-12-27T10:00:00+08:00",
            }
        ],
        changed_paths=["a.py"],
        workspace_version="v1",
        last_edit_at=1,
    )
    assert failed["state"] == "failed" and "失败" in failed["honest_message"]
    good_report = {
        "report_id": "r3",
        "status": "passed",
        "tool": "pytest",
        "changed_files": ["a.py"],
        "workspace_version": "v1",
        "at": "2026-12-27T10:00:10+08:00",
    }
    stale = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[good_report],
        changed_paths=["a.py"],
        workspace_version="v1",
        last_edit_at=9999999999.0,
    )
    assert stale["state"] == "stale_report"
    scope = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[good_report],
        changed_paths=["a.py", "b.py"],
        workspace_version="v1",
    )
    assert scope["state"] == "scope_mismatch"
    version = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[good_report],
        changed_paths=["a.py"],
        workspace_version="v2",
    )
    assert version["state"] == "version_mismatch"
    checks = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[good_report],
        changed_paths=["a.py"],
        workspace_version="v1",
        required_checks=("pytest", "ruff"),
    )
    assert checks["state"] == "missing_required_checks"
    ok = evaluate_delivery_gate(
        claim_kind="pass_claim",
        saw_edit=True,
        reports=[good_report],
        changed_paths=["a.py"],
        workspace_version="v1",
        required_checks=("pytest",),
    )
    assert ok["decision"] == "publish" and ok["state"] == "passed"
    assert ok["report_refs"] == ["r3"]


def test_replay_delivery_gates_and_audit_metrics() -> None:
    """审计层用同一纯规则回放 claim_checked 与报告/编辑事件。"""
    events: list[dict[str, Any]] = [
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "tool": "edit_file",
            "status": "ok",
            "target_paths": ["a.py"],
        },
        {
            "type": "harness/verification_report",
            "turn_id": "t1",
            "report_id": "r1",
            "status": "passed",
            "tool": "pytest",
            "changed_files": ["a.py"],
            "workspace_version": "v1",
            "at": "2026-12-27T10:00:10+08:00",
        },
        {
            "type": "harness/claim_checked",
            "turn_id": "t1",
            "claim_id": "claim-t1",
            "kind": "pass_claim",
            "state": "confirmed",
        },
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "tool": "write_file",
            "status": "ok",
            "target_paths": ["b.py"],
        },
        {
            "type": "harness/verification_report",
            "turn_id": "t2",
            "report_id": "r2",
            "status": "failed",
            "tool": "pytest",
            "changed_files": ["b.py"],
            "workspace_version": "v2",
            "at": "2026-12-27T10:05:00+08:00",
        },
        {
            "type": "harness/claim_checked",
            "turn_id": "t2",
            "claim_id": "claim-t2",
            "kind": "pass_claim",
            "state": "false_positive",
        },
        {
            "type": "harness/claim_checked",
            "turn_id": "t3",
            "claim_id": "claim-t3",
            "kind": "completion_claim",
            "state": "insufficient",
        },
    ]
    gates = replay_delivery_gates(events)
    assert [g["decision"] for g in gates] == ["publish", "block_success", "not_applicable"]
    assert [g["state"] for g in gates] == ["passed", "failed", "not_required"]
    metrics = aggregate_harness_metrics(events)
    assert metrics["delivery_gate"] == {
        "claims": 3,
        "passed": 1,
        "blocked": 1,
        "not_applicable": 1,
        "by_state": {"passed": 1, "failed": 1, "not_required": 1},
    }


def test_record_verification_run_adds_scope_files_and_version(tmp_path: Path) -> None:
    """L3 记录验证报告时带作用域、改动文件与工作树版本，供门禁核对。"""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=tmp_path, check=True)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")

    class _Report:
        def to_compact_dict(self) -> dict[str, Any]:
            return {"report_id": "r1", "status": "passed", "tool": "pytest"}

    recorded: list[tuple[str, dict[str, Any]]] = []

    class _Session:
        def record_telemetry(self, event_type: str, payload: dict[str, Any]) -> None:
            recorded.append((event_type, payload))

    run = SimpleNamespace(root=str(tmp_path), args={"scope": "changed"}, reports=[_Report()])
    record_verification_run(_Session(), cast(Any, run))
    assert recorded and recorded[0][0] == "harness/verification_report"
    payload = recorded[0][1]
    assert payload["scope"] == "changed"
    assert payload["changed_files"] == ["a.py"]
    assert payload["workspace_version"]


class _GateLLM:
    model_name = "test-model"

    def __init__(self) -> None:
        self.step = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.step += 1
        if self.step == 1:
            yield TurnComplete(
                AssistantTurn(
                    "",
                    [
                        ToolCall(
                            "w1",
                            "write_file",
                            json.dumps({"path": "a.py", "content": "x = 1\n"}),
                        )
                    ],
                )
            )
            return
        yield TextDelta("测试全部通过")
        yield TurnComplete(AssistantTurn("测试全部通过"))


@pytest.mark.parametrize("mode", ["observe", "enforce"])
async def test_agent_claim_gate_blocks_without_extra_turns(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """observe 只记录门禁判决；enforce 阻止成功状态但不追加模型轮次。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    llm = _GateLLM()
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        policy=RuntimePolicy(claim_gate_mode=mode),
    )
    try:
        await agent.run(session, "改文件")
    finally:
        await agent.aclose()
    assert llm.step == (3 if mode == "enforce" else 2)  # enforce 仅纠偏一次，不无限追加模型轮次
    events = store.read_events(session.id)
    gate = next(e for e in events if e["type"] == "harness/claim_gate")
    assert gate["decision"] == "block_success" and gate["state"] == "unverified"
    assert gate["mode"] == mode and gate["enforced"] is (mode == "enforce")
    checked = next(e for e in events if e["type"] == "harness/claim_checked")
    if mode == "enforce":
        assert checked["state"] == "false_positive"
        assert checked["gate_decision"] == "block_success"
    else:
        assert checked["state"] == "insufficient"


def test_delivery_gate_accepts_cpp_make_verification_after_edit(tmp_path: Path) -> None:
    """修改 C++ 源码后若执行了成功的构建/测试命令（如 make），门禁不应误拦。"""
    import time

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = make_agent(
        llm=cast(LLM, _GateLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        policy=RuntimePolicy(claim_gate_mode="enforce"),
    )
    agent._turn_did_edit = True
    agent._turn_edited_paths = ["mediatransform/pmt_packer.cpp"]
    now = time.time()
    agent._last_edit_at = now

    # 未执行任何构建/测试验证时应拦截
    agent._last_verify_at = None
    assert agent._should_block_unverified_claim(session, "已修复完成并通过。") is True

    # 编辑之后执行了通过的 make/cmake 等验证命令时应放行
    agent._last_verify_at = now + 1.0
    session.record_telemetry(
        "harness/verification_report",
        {
            "report_id": "make-1",
            "tool": "make",
            "command": "make",
            "status": "passed",
            "changed_files": agent._turn_edited_paths,
            "workspace_version": agent._workspace_version(),
            "at": now + 1.0,
        },
    )
    assert agent._should_block_unverified_claim(session, "已修复完成并通过。") is False

    # 验证之后再次修改代码但未重新验证，应重新拦截
    agent._last_edit_at = now + 2.0
    assert agent._should_block_unverified_claim(session, "已修复完成并通过。") is True


@pytest.mark.asyncio
async def test_delivery_gate_prompt_is_language_agnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """门禁拦截注入的提示词不得硬编码 pytest/ruff 等 Python 专用工具。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    llm = _GateLLM()
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        policy=RuntimePolicy(claim_gate_mode="enforce"),
    )
    try:
        await agent.run(session, "改文件")
    finally:
        await agent.aclose()
    gate_msgs = [
        str(m.get("content", ""))
        for m in session.messages
        if m.get("role") == "user" and "[交付验证门禁]" in str(m.get("content", ""))
    ]
    assert len(gate_msgs) == 1
    assert "pytest" not in gate_msgs[0]
    assert "ruff" not in gate_msgs[0]
