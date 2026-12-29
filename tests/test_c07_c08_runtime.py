from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2 as httpx
from _runtime_factories import make_agent
from openai import AsyncOpenAI, BadRequestError
from pydantic import SecretStr
from pytest import MonkeyPatch, raises

from xsgent import model_catalog
from xsgent.agent.approval import ApprovalService
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import ToolRegistry
from xsgent.config import RuntimePolicy, Settings
from xsgent.llm import LLM, LLMError


async def test_catalog_effort_reaches_wire_and_verify_restores_base(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    levels: list[str] = ["medium", "high"]
    monkeypatch.setattr(
        model_catalog,
        "model_limits",
        lambda *_args: model_catalog.ModelLimits(reasoning_levels=tuple(levels)),
    )
    calls: list[str | None] = []
    reject = False

    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop"
                    )
                ],
            )

        async def close(self):
            pass

    async def create(**kwargs: Any) -> Stream:
        effort = kwargs.get("reasoning_effort")
        calls.append(effort)
        if reject and effort == "medium":
            request = httpx.Request("POST", "https://fake.example/v1/chat/completions")
            response = httpx.Response(400, request=request)
            raise BadRequestError("invalid reasoning_effort", response=response, body={})
        return Stream()

    llm = LLM(
        Settings(api_key=SecretStr("test"), model="test-model", reasoning_effort="high"),
        cast(
            AsyncOpenAI,
            SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
        ),
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = make_agent(
        llm=llm,
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session, []),
        model="test-model",
        reasoning_effort="high",
        policy=RuntimePolicy(effort_policy_mode="enforce"),
    )

    async def step():
        return await agent._collect_turn(
            [{"role": "user", "content": "test"}], [], session=session, step=1
        )

    try:
        await step()
        agent._turn_did_edit = True
        await step()
        agent._turn_did_edit = False
        levels[:] = []
        await step()
        levels[:] = ["high"]
        await step()
        levels[:] = ["medium", "high"]
        reject = True
        with raises(LLMError):
            await step()
        assert llm.reasoning_effort_support("medium") is False
        await step()
        levels[:] = ["medium", "max"]
        agent._reasoning_effort = "max"
        agent._turn_did_edit = True
        await step()
        agent._reasoning_effort = None
        await step()
        agent._turn_did_edit = False
        # An explicit baseline rejected by gateway is never stripped or downgraded silently.
        agent._reasoning_effort = "medium"
        with raises(LLMError):
            await step()
    finally:
        await agent.aclose()
    assert calls == ["medium", "high", "high", "high", "medium", "high", "xhigh", None, "medium"]
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    policy = [e for e in events if e.get("type") == "harness/effort_policy"]
    assert policy[0]["applied"] is True
    assert policy[4]["applied"] is True
    assert policy[4]["applied_scope"] == "request_override_selected"
    assert policy[2]["reason"] == "unknown_provider_capability"
    assert policy[3]["reason"] == "unsupported_by_provider"
    wire = [e for e in events if e.get("type") == "llm/call"]
    assert [e["reasoning_effort"] for e in wire] == [*calls[:6], "max", *calls[7:]]
    assert wire[4]["http_status"] == 400
    assert wire[4]["status"] != "success"
    assert wire[5]["reasoning_effort"] == "high"
