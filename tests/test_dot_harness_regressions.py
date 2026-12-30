"""内核审查回归：覆盖实际工具运行、流关闭、验证快照及预算边界。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from openai import AsyncOpenAI
from pydantic import SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import ContextPipeline, SecurityGate, ToolRuntime, WorkspaceState
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.baseline import compute_snapshot, config_fingerprint
from xsgent.agent.toolchain.contract import Coverage, Verdict
from xsgent.agent.toolchain.facade import VerifyRequest, run_verify
from xsgent.agent.toolchain.runner import ExecSpec, RawExecution
from xsgent.agent.tools import ToolContext, build_default_registry
from xsgent.config import ModelPrice, RuntimePolicy, Settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)


async def test_version_probe_respects_disabled_sandbox(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    script = tmp_path / "fixture.py"
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n")
    context = ToolContext(
        tmp_path,
        provider=None,
        policy=SandboxExecutionPolicy(
            mode=SandboxMode.READ_ONLY,
            workspace_root=tmp_path,
        ),
    )
    result = await run_verify(
        VerifyRequest(checks=["pytest"]),
        context,
        command_lookup=lambda _: [sys.executable, str(script)],
        changed_files_override=[],
    )
    assert result.verdict is Verdict.UNKNOWN
    assert not marker.exists()


async def test_read_cache_only_delivered_lines_and_valid_parameters(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text(
        "".join(f"LINE_{i:04d}_" + "x" * 180 + "\n" for i in range(1, 701))
    )
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    registry = build_default_registry(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path, tracker=registry.files),
        security=SecurityGate(
            approval_service=ApprovalService(session, []),
            permission_rules=(),
            workspace_root=tmp_path,
        ),
    )

    async def read(cid: str, **kwargs: Any) -> str:
        return await runtime.execute_tool_call(
            ToolCall(cid, "read_file", json.dumps({"path": "big.txt", **kwargs})),
            session=session,
            mode=SandboxMode.WORKSPACE_WRITE,
            executor=registry,
            is_in_context=lambda _: True,
        )

    first = await read("c1")
    assert "LINE_0500_" not in first
    assert "未重复读取" in await read("c2", offset=5, limit=2)
    assert "LINE_0500_" in await read("c3", offset=500, limit=3)
    assert (await read("c4", offset=0, limit=2)).startswith("错误")


class _ScriptedModel:
    model_name = "test-model"

    def __init__(self, turns: list[AssistantTurn], usage: TokenUsage | None = None) -> None:
        self.turns = iter(turns)
        self.efforts: list[str | None] = []
        self.usage = usage

    async def stream_turn(self, messages: Any, tools: Any = None, *, reasoning_effort=None):
        del messages, tools
        self.efforts.append(reasoning_effort)
        yield TurnComplete(next(self.turns), usage=self.usage)


async def test_read_dedup_is_not_failure_signal(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("ok\n")
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    fake = _ScriptedModel(
        [
            AssistantTurn(
                content="", tool_calls=[ToolCall(f"c{i}", "read_file", '{"path":"a.txt"}')]
            )
            for i in range(3)
        ]
        + [AssistantTurn(content="done")]
    )
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        branch_router_enabled=False,
        max_branch_depth=1,
        reasoning_effort="high",
        policy=RuntimePolicy(effort_policy_mode="enforce"),
    )
    try:
        await agent.run(session, "read")
        assert agent._budget.consecutive_errors == 0
        assert "xhigh" not in fake.efforts
    finally:
        await agent.aclose()


async def test_effort_across_streams_and_cross_task_close() -> None:
    received: list[Any] = []
    closed: list[bool] = []

    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="text", tool_calls=None), finish_reason=None
                    )
                ],
            )

        async def close(self):
            closed.append(True)

    async def create(**kwargs: Any) -> Stream:
        received.append(kwargs.get("reasoning_effort"))
        return Stream()

    client = cast(
        AsyncOpenAI,
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    llm = LLM(
        Settings(api_key=SecretStr("test"), model="test-model", reasoning_effort="medium"), client
    )
    a = cast(AsyncGenerator[StreamEvent, None], llm.stream_turn([], reasoning_effort="high"))
    b = cast(AsyncGenerator[StreamEvent, None], llm.stream_turn([]))
    assert isinstance(await anext(a), TextDelta)
    assert isinstance(await anext(b), TextDelta)
    await b.aclose()
    await asyncio.create_task(a.aclose())
    assert received == ["high", "medium"]
    assert len(closed) == 2
    assert llm._effective_reasoning_effort() == "medium"


class _CheckRunner:
    def __init__(self, root: Path, *, mutate: bool = False, output: str = "1 passed in 0.01s"):
        self.root = root
        self.mutate = mutate
        self.output = output

    async def run(self, spec: ExecSpec, context: ToolContext) -> RawExecution:
        del spec, context
        if self.mutate:
            (self.root / "sample.py").write_text("result = 2\n")
        return RawExecution(exit_code=0, stdout=self.output)

    async def probe_version(self, name: str, prefix: Any, context: ToolContext) -> str:
        del name, prefix, context
        return "test-version"


async def test_changed_snapshot_and_all_skipped_are_not_clean(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text("result = 1\n")
    before = compute_snapshot(tmp_path)
    changed = await run_verify(
        VerifyRequest(checks=["pytest"]),
        ToolContext(tmp_path),
        runner=_CheckRunner(tmp_path, mutate=True),
        command_lookup=lambda name: [name],
        changed_files_override=[],
    )
    assert changed.verdict is Verdict.UNKNOWN and changed.coverage is Coverage.PARTIAL
    assert changed.snapshot == before != compute_snapshot(tmp_path)
    skipped = await run_verify(
        VerifyRequest(checks=["pytest"]),
        ToolContext(tmp_path),
        runner=_CheckRunner(tmp_path, output="1 skipped in 0.01s"),
        command_lookup=lambda name: [name],
        changed_files_override=[],
    )
    assert skipped.verdict is Verdict.UNKNOWN
    passed = await run_verify(
        VerifyRequest(checks=["pytest"]),
        ToolContext(tmp_path),
        runner=_CheckRunner(tmp_path),
        command_lookup=lambda name: [name],
        changed_files_override=[],
    )
    assert passed.verdict is Verdict.CLEAN


def test_non_python_configs_change_snapshot_and_comparability(tmp_path: Path) -> None:
    cfg = tmp_path / "tsconfig.json"
    cfg.write_text('{"compilerOptions":{"strict":false}}')
    before = (compute_snapshot(tmp_path), config_fingerprint(tmp_path, ["tsc"]))
    cfg.write_text('{"compilerOptions":{"strict":true}}')
    after = (compute_snapshot(tmp_path), config_fingerprint(tmp_path, ["tsc"]))
    assert all(a != b for a, b in zip(before, after, strict=True))


async def test_final_answer_over_budget_is_preserved_but_not_success(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    fake = _ScriptedModel([AssistantTurn(content="done")], TokenUsage(10000, 5000, 15000))
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_budget_usd=0.15,
        model_price=ModelPrice(model="test-model", input_per_million=10, output_per_million=20),
    )
    try:
        with pytest.raises(AgentError, match="费用熔断") as exc:
            await agent.run(session, "answer")
        assert exc.value.error_code == "BUDGET_EXCEEDED"
        assert session.messages[-1].get("content") == "done"
        assert session.usage.total_tokens == 15000
    finally:
        await agent.aclose()


def test_context_pipeline_reports_irreducible_overflow() -> None:
    result = ContextPipeline().assemble(
        "sys", [{"role": "user", "content": "x" * 9000}], max_tokens=1000, reserve_tokens=100
    )
    assert result.budget_exceeded and result.estimated_tokens > 1000
    assert result.messages[-1]["content"] == "x" * 9000


@pytest.mark.parametrize("parallelism", [2, 4])
async def test_budget_is_shared_between_real_model_clients(parallelism: int) -> None:
    from xsgent.agent.cost import calculate_cost
    from xsgent.llm import ACTIVE_SPEND_BUDGET, BudgetLimitError, SpendBudget

    calls: list[str] = []

    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=10000,
                    completion_tokens=5000,
                    total_tokens=15000,
                ),
            )

        async def close(self):
            pass

    async def create(**kwargs: Any) -> Stream:
        calls.append(kwargs["model"])
        return Stream()

    client = cast(
        AsyncOpenAI,
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    price = ModelPrice(model="test-model", input_per_million=10, output_per_million=20)
    settings = Settings(api_key=SecretStr("test"), model="test-model", pricing=(price,))
    clients = [LLM(settings, client) for _ in range(parallelism)]
    ledger = SpendBudget(0.15, lambda usage, p: calculate_cost(usage, p).total_cost, price)
    token = ACTIVE_SPEND_BUDGET.set(ledger)
    try:
        # 多个并发请求共同使用一个账本；在没有真实输出上限和逐次计价证据时，
        # 不得用任意估算预留替代串行准入。先结算的请求令其余全部拒绝。
        async def run(llm: LLM):
            return [event async for event in llm.stream_turn([])]

        results = await asyncio.gather(*(run(llm) for llm in clients), return_exceptions=True)
        assert len(calls) == 1
        assert ledger.spent == pytest.approx(0.2)
        assert sum(isinstance(result, BudgetLimitError) for result in results) == parallelism - 1
    finally:
        ACTIVE_SPEND_BUDGET.reset(token)


async def test_observe_heartbeat_does_not_cancel_pending_read() -> None:
    class Delayed:
        async def __aiter__(self):
            await asyncio.sleep(1.1)
            yield SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="ok", tool_calls=None), finish_reason=None
                    )
                ],
            )

        async def close(self):
            pass

    async def create(**_: Any) -> Delayed:
        return Delayed()

    client = cast(
        AsyncOpenAI,
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    llm = LLM(Settings(api_key=SecretStr("test"), model="test-model"), client)
    events = [e async for e in llm.stream_turn([], request_mode="observe")]
    assert any(isinstance(e, TextDelta) and e.text == "ok" for e in events)
    assert isinstance(events[-1], TurnComplete)
