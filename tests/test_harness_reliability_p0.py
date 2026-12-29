"""阶段 1 P0 正确性与测量可信度回归测试。"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent, make_branch_engine

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import BranchSpec, BranchTurnResult
from xsgent.agent.loop import Agent, AgentError
from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import detect_masked_verify_failure, harness_fingerprint
from xsgent.agent.tools import Tool, ToolRegistry
from xsgent.app.audit.aggregator import build_multi_session_audit, build_session_audit
from xsgent.app.audit.rsi import _review_state_for_sessions, compute_rsi_from_audits
from xsgent.app.audit.sensors import evaluate_findings
from xsgent.app.audit.to_eval import _extract_turn_prompt
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete
from xsgent.status import classify_verify_level, is_verify_command

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"


def _load_eval_runner() -> Any:
    mod_name = "xsgent_evals_run_p0"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, EVALS_DIR / "run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------- 1. 验证命令识别与退出码掩盖 ----------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("uv run pytest -q", True),
        ("uv run --offline pyright", True),
        ("export FOO=1 && uv run pytest -q", True),
        ("source .venv/bin/activate && pytest tests/", True),
        (".venv/bin/python -m pytest -q", True),
        ("git diff --check && uv run pytest -q | tail -n 20", True),
        ("uv run ruff format x.py", False),
        ("uv run ruff format --check x.py", True),
        ("black foo.py", False),
        ("black --check foo.py", True),
        ("ls -la", False),
    ],
)
def test_is_verify_command_handles_compound_and_excludes_format_writes(
    command: str, expected: bool
) -> None:
    """复合命令、venv 路径、带选项 uv run 均应识别，纯格式化写入应排除。"""
    assert is_verify_command(command) is expected


def test_classify_verify_level() -> None:
    assert classify_verify_level("uv run ruff check .") == "L1"
    assert classify_verify_level("uv run pyright") == "L2"
    assert classify_verify_level("uv run pytest -q") == "L3"
    assert classify_verify_level("ctest --output-on-failure") == "L4"
    assert classify_verify_level("echo hello") == "L0"


@pytest.mark.parametrize(
    ("command", "output", "expect_hit"),
    [
        ("uv run pytest -q | tail -n 5", "13 failed, 1132 passed in 12.3s", True),
        ("uv run pytest -q | tail -n 5", "1145 passed in 8.1s", False),
        ("uv run ruff check . | head", "Found 3 errors.", True),
        ("uv run pyright | tail", "0 errors, 2 warnings, 0 informations", False),
        ("uv run pyright | tail", "2 errors, 1 warning, 0 informations", True),
        ("echo 13 failed, 2 passed", "13 failed, 2 passed", False),
    ],
)
def test_detect_masked_verify_failure(command: str, output: str, expect_hit: bool) -> None:
    hit = detect_masked_verify_failure(command, output)
    assert (hit is not None) is expect_hit


# ---------- 2. Swarm 否定验收禁止自然语言兜底放行 ----------


class _NegativeTextLLM:
    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[Any]:
        del messages, tools
        text = self._answers.pop(0) if self._answers else "未验收通过"
        yield TextDelta(text)
        yield TurnComplete(
            turn=AssistantTurn(content=text, tool_calls=[]),
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def _make_agent(llm: Any, reg: ToolRegistry, session: Any) -> Agent:
    svc = ApprovalService(session, [])
    return make_agent(llm=llm, registry=reg, approval_service=svc)


async def test_branch_verifier_negative_text_never_auto_approves(tmp_path: Path) -> None:
    """验收分支未调用 branch_review 且回答含否定词时，绝不得自然语言放行。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    verifier_calls = 0

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal verifier_calls
        del prompt, seed_messages
        if handle.snapshot.role == "verifier":
            verifier_calls += 1
            return BranchTurnResult(
                status="completed",
                answer="do not approve, approve=false, 未验收通过",
            )
        return BranchTurnResult(status="completed", answer="done")

    engine = make_branch_engine(
        parent_session_id=session.id,
        snapshot_dir=tmp_path / "sessions" / session.id / "branches",
        runner=runner,
        on_event=lambda t, p: session.record_telemetry(t, p),
        max_active_branches=2,
        max_review_rounds=1,
    )
    try:
        await engine.spawn(
            BranchSpec(
                name="impl",
                description="实现 X",
                prompt="do it",
                acceptance="实现 X 并验证",
                verify=True,
                wait=False,
            )
        )
        await engine.wait(["impl"], until="done", timeout_seconds=5)
        snap = engine.resolve("impl").snapshot
        assert snap.state != "completed"
        assert verifier_calls >= 2
        ev_types = [ev.get("type") for ev in engine.graph.events_since(0)]
        assert "branch/review_invalid" in ev_types
    finally:
        await engine.aclose()


# ---------- 3. to_eval 精确提取目标回合用户提问 ----------


def test_extract_turn_prompt_matches_actual_event_order(tmp_path: Path) -> None:
    """先写 turn/started 再写 user message 时，须精准返回本轮提问而非上一轮。"""
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(cwd=tmp_path)
    sess.record_telemetry("turn/started", {"turn_id": "t1"})
    sess.append_message({"role": "user", "content": "第一轮问题"})
    sess.record_telemetry("turn/started", {"turn_id": "t2"})
    sess.append_message({"role": "user", "content": "第二轮真实问题"})

    assert _extract_turn_prompt(store, sess.id, "t2") == "第二轮真实问题"
    assert _extract_turn_prompt(store, sess.id, "t1") == "第一轮问题"
    with pytest.raises(ValueError, match="找不到指定回合"):
        _extract_turn_prompt(store, sess.id, "t_missing")


# ---------- 4. evals/run.py 异常与缺失用量不误判 ----------


def test_evals_rejects_nonzero_exit_and_keeps_missing_usage_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _load_eval_runner()
    fake = tmp_path / "fail_cli.py"
    fake.write_text(
        "import json, sys\n"
        "print(json.dumps({'session_id': None, 'result': 'ok', 'is_error': False, 'usage': {}}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake}")
    task = runner.load_task(EVALS_DIR / "tasks" / "c-explain-only")
    rec = runner.run_task(task, attempt=1, model=None, permission="workspace-write", keep=False)
    assert rec["execution_ok"] is False
    assert rec["passed"] is False
    assert rec["tokens"] is None
    summary = runner.summarize([rec])
    assert summary["__all__"]["tokens"] is None
    assert summary["__all__"]["usage_coverage"] == 0.0


# ---------- 5. 编辑后验证状态机、后台结果关联与插话来源 ----------


def test_audit_verify_state_machine_and_interjection_source(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(cwd=tmp_path)
    sess.record_telemetry("turn/started", {"turn_id": "t1"})
    sess.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "c1", "tool": "edit_file", "status": "ok", "step": 1},
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t1",
            "call_id": "c2",
            "tool": "run_command",
            "status": "ok",
            "step": 2,
            "cmd": {"command_preview": "uv run pytest -q", "is_verify": True, "exit_code": 0},
        },
    )
    # 再次编辑，此前验证应失效！
    sess.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "c3", "tool": "edit_file", "status": "ok", "step": 3},
    )
    # 系统权限变更插话不应算进用户纠偏
    sess.record_telemetry(
        "turn/interjection", {"step": 3, "chars": 20, "source": "system_permission"}
    )
    sess.record_telemetry("turn/interjection", {"step": 4, "chars": 10, "source": "user"})
    # 非命令工具错误应进入 RSI
    sess.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "c4", "tool": "calculate", "status": "failed", "step": 4},
    )
    # 后台验证任务最终失败
    sess.record_telemetry("turn/started", {"turn_id": "t2"})
    sess.record_telemetry(
        "tool/executed",
        {"turn_id": "t2", "call_id": "c5", "tool": "edit_file", "status": "ok", "step": 5},
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t2",
            "call_id": "c6",
            "tool": "run_command",
            "status": "ok",
            "step": 6,
            "cmd": {
                "command_preview": "uv run pytest -q",
                "is_verify": True,
                "background": True,
                "job_id": "bg-1",
            },
        },
    )
    sess.record_telemetry(
        "bg_job/completed",
        {"job_id": "bg-1", "command_preview": "uv run pytest -q", "exit_code": 1},
    )

    doc = build_session_audit(store, sess.id)
    evl = doc["outcome_and_rework"]["edit_verify_loop"]
    assert evl["turns_with_edits"] == 2
    assert evl["final_verify_green_turns"] == 0
    assert doc["outcome_and_rework"]["user_friction"]["interjections"] == 1
    assert doc["outcome_and_rework"]["user_friction"]["system_interjections"] == 1

    rsi = compute_rsi_from_audits([doc], since_days=None)
    keys = {item["key"] for item in rsi["failure_registry"]}
    assert "TOOL:calculate" in keys


def test_rsi_flagged_not_overridden_by_commit() -> None:
    state = _review_state_for_sessions(
        [
            {"status": "resolved", "entries": [{"linked_commit": "abc1234"}]},
            {"status": "flagged", "entries": []},
        ]
    )
    assert state["status"] == "flagged"


def test_empty_session_unscorable_excluded_from_multi_avg(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    empty = store.create(cwd=tmp_path)
    empty_doc = build_session_audit(store, empty.id)
    assert empty_doc["diagnostics"]["health_score"] is None
    assert evaluate_findings({})["unscorable"] is True
    multi = build_multi_session_audit(store, since_days=None)
    assert multi["overall"]["health_score_avg"] is None


def test_harness_fingerprint_contains_dirty_and_hash() -> None:
    fp = harness_fingerprint()
    assert "harness_dirty" in fp
    assert "harness_source_hash" in fp
    assert isinstance(fp["harness_dirty"], bool)


# ---------- 6. loop.py finish_reason=length 截断检测与安全恢复 ----------


class _TruncatingLLM:
    def __init__(self, steps: list[tuple[str, list[ToolCall], str | None]]) -> None:
        self._steps = list(steps)

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[Any]:
        del messages, tools
        text, calls, finish = self._steps.pop(0)
        if text:
            yield TextDelta(text)
        yield TurnComplete(
            turn=AssistantTurn(content=text, tool_calls=calls),
            usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            finish_reason=finish,
        )


async def test_loop_recovers_truncated_text_and_blocks_truncated_tool_call(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    s1 = store.create(cwd=tmp_path)
    llm1 = _TruncatingLLM(
        [
            ("第一半", [], "length"),
            ("完整收尾", [], "stop"),
        ]
    )
    agent1 = _make_agent(llm1, ToolRegistry(tmp_path), s1)
    out = await agent1.run(s1, "开始")
    assert out == "完整收尾"

    # 连续截断工具调用：绝不得执行，且须报错中止
    s2 = store.create(cwd=tmp_path)
    called: list[str] = []
    reg = ToolRegistry(tmp_path)

    async def boom(args: Any, ctx: Any) -> str:
        del args, ctx
        called.append("ran")
        return "ok"

    from pydantic import BaseModel

    class _Empty(BaseModel):
        pass

    reg.register(Tool("side_effect", "side", _Empty, boom))
    bad_call = ToolCall(id="tc1", name="side_effect", arguments="{")
    llm2 = _TruncatingLLM(
        [
            ("", [bad_call], "length"),
            ("", [bad_call], "length"),
            ("", [bad_call], "length"),
        ]
    )
    agent2 = _make_agent(llm2, reg, s2)
    with pytest.raises(AgentError, match="长度上限"):
        await agent2.run(s2, "执行")
    assert called == []


def test_edit_protection_includes_snippet_and_duplicate_line_numbers(tmp_path: Path) -> None:
    """先读后写拒绝应附带带行号预览；old_string 不唯一应列出候选行号。"""
    from xsgent.agent.tools import FileEdit, FileStateTracker, ToolError, _apply_edit

    target = tmp_path / "demo.py"
    target.write_text("alpha = 1\nbeta = 2\nalpha = 1\n", encoding="utf-8")
    tracker = FileStateTracker()
    with pytest.raises(ToolError) as exc_info:
        tracker.check_writable(target, "demo.py")
    assert "最新完整内容预览" in str(exc_info.value)
    assert "alpha = 1" in str(exc_info.value)

    with pytest.raises(ToolError) as dup_exc:
        _apply_edit(
            target.read_text(encoding="utf-8"),
            "demo.py",
            FileEdit(old_string="alpha = 1", new_string="alpha = 2"),
        )
    assert "L1" in str(dup_exc.value) and "L3" in str(dup_exc.value)
