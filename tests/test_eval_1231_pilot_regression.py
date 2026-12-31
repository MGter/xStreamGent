"""Synthetic reproductions of the v0.43.2 paid pilot infrastructure failures.

The loopback provider tests CLI, branch dispatch, budget and judge together;
no user logs, endpoint, credentials or paid inference are used.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from test_paired_benchmark import bench

from xsgent.config import ModelPrice
from xsgent.llm import BudgetLimitError, SpendBudget


@pytest.mark.parametrize("strategy", ["single", "subagent_readonly"])
def test_readonly_pilot_preserves_workspace_and_pins_branch_model(
    strategy: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = bench._load_eval_runner()
    task = runner.load_task(runner.EVALS_DIR / "tasks" / "triage-service-bind")
    answer = runner.reference_answer(task)
    calls: list[str] = []
    monkeypatch.setenv("XSGENT_BRANCH_MODEL", "unpriced-model")
    for key in list(os.environ):
        if "PROXY" in key.upper():
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *_args: Any) -> None:
            pass

        def respond(self, body: bytes, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self.respond(json.dumps({
                "object": "list", "data": [{"object": "model", "id": "selected-model"}],
            }).encode(), "application/json")

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(str(request["model"]))
            n = len(calls)
            common = {
                "id": f"synthetic-{n}", "object": "chat.completion.chunk",
                "created": 1, "model": request["model"],
            }
            delta: dict[str, Any] = {"role": "assistant", "content": answer}
            finish = "stop"
            if n == 1:
                if strategy == "single":
                    tool = "read_file"
                    args: dict[str, Any] = {"path": "logs/journal.log"}
                else:
                    tool = "branch_spawn"
                    args = {
                        "name": "fix-auth", "description": "Synthetic evidence",
                        "prompt": "Read the fixture and report evidence.", "wait": True,
                        "isolation": "none", "model": "unpriced-model",
                    }
                delta = {
                    "role": "assistant", "tool_calls": [{
                        "index": 0, "id": "synthetic-call", "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }],
                }
                finish = "tool_calls"
            chunks = [
                {**common, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                {**common, "choices": [], "usage": {
                    "prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
                }},
            ]
            content = "".join("data: " + json.dumps(x) + "\n\n" for x in chunks)
            self.respond((content + "data: [DONE]\n\n").encode(), "text/event-stream")

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    except OSError as exc:
        pytest.skip(f"environment disallows loopback socket: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        frozen = {"config.toml": (
            'api_key = "synthetic-only"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
            'model = "selected-model"\napi_format = "openai-chat"\n'
            'branch_model = "unpriced-model"\nsuggest_next = false\n'
            '[pricing.selected-model]\ninput_per_million = 0.15\n'
            'output_per_million = 0.6\ncurrency = "USD"\n'
        ).encode()}
        record = bench._real_run_task(
            runner, task, bench.STRATEGIES[strategy], attempt=1,
            model="selected-model", reasoning_effort="high", permission="read-only",
            command_prefix=[sys.executable, "-m", "xsgent"], frozen_config=frozen,
            per_attempt_budget_usd=0.5,
        )
        assert record["passed"] is True, json.dumps(record, ensure_ascii=False)
        assert record["strategy_adhered"] is True, record
        assert record["budget_failure_reasons"] == []
        assert record["usage_verified"] and record["cost_complete"]
        assert set(calls) == {"selected-model"}
        if strategy == "subagent_readonly":
            assert record["observed_branch_models"] == ["selected-model"]
            assert record["subagent_tokens"] > 0
            assert len(calls) >= 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_pre_send_price_failure_and_unknown_settlement_are_distinct() -> None:
    price = ModelPrice(model="selected", input_per_million=1, output_per_million=1)
    budget = SpendBudget(0.5, lambda _u, _p: 0.001, price)
    with pytest.raises(BudgetLimitError):
        async with budget.serial_admission(unit_id="fix-auth", model="unpriced"):
            budget.price_for("unpriced", None)
    assert budget.spent == 0
    assert budget.admission_events[-1]["budget_unknown_reason"] == "price_unavailable"
    assert budget.admission_events[-1]["model"] == "unpriced"
    other = SpendBudget(0.5, lambda _u, _p: 0.001, price)
    async with other.serial_admission(unit_id="fix-auth", model="selected"):
        other.charge(None, price)
    assert other.admission_events[-1]["budget_unknown_reason"] == "usage_or_cache_price_unavailable"


def test_nonadherent_real_pairs_are_not_strategy_wins() -> None:
    a = {"task": "triage", "attempt": 1, "fake": False, "passed": False,
         "strategy_adhered": True, "execution_ok": True}
    b = dict(a, passed=True, strategy_adhered=False)
    report = bench.compare_paired("single", [a], "subagent_readonly", [b])
    assert report["comparable"] is False
    assert report["strategy_conclusion_available"] is False
    assert report["valid_strategy_pairs"] == 0
    assert report["losses"] == 1  # raw observed outcome remains visible


def test_partial_accounting_does_not_look_complete() -> None:
    row = {
        "task": "triage", "attempt": 1, "fake": False, "passed": True,
        "strategy_adhered": True, "execution_ok": True, "cost_usd": 0.01,
        "tokens": {"total_tokens": 100}, "cost_complete": False, "usage_verified": False,
    }
    result = bench.summarize_strategy([row])
    assert result["total_cost_usd"] == 0.01  # Known subtotal, not a complete bill.
    assert result["cost_coverage"] == result["usage_coverage"] == 0
    assert result["cost_per_successful_task"] is None
    assert result["compliant_subset"]["tokens_mean"] is None
