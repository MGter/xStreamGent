"""Real app assembly -> SDK wire -> tool permission/execution -> session telemetry."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from test_llm import FakeStream, _chunk, _tool_delta

from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.app.preferences import save_known_workspaces
from xsgent.app.turns import run_agent_turn
from xsgent.config import PrivacyProxySettings, Settings
from xsgent.llm import LLM
from xsgent.privacy_proxy import ACTIVE_PRIVACY_CONTEXT


class Renderer:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.results: list[str] = []

    def privacy_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def tool_result(self, _call: Any, result: str) -> None:
        self.results.append(result)

    def __getattr__(self, _name: str) -> Any:
        return lambda *_a, **_kw: None


@pytest.mark.asyncio
async def test_privacy_real_app_turn_and_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cloud test container uses a rootless ownership map. Replace only
    # the OS binary trust oracle; the real subprocess still receives argv.
    if os.name == "posix":
        import shutil

        from xsgent.agent import privacy_execution

        cat = shutil.which("cat")
        assert cat is not None
        monkeypatch.setattr(
            privacy_execution, "_trusted_local_binary", lambda name: cat if name == "cat" else None
        )
    home = tmp_path / "xsg-home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    root = tmp_path / "OrchidDemoSynthetic"
    root.mkdir()
    f = root / "proof.txt"
    f.write_text("LOCAL_PROOF_123\nSyntheticCodenameZeta\n", encoding="utf-8")
    save_known_workspaces([{"workspace": str(root), "place": str(root), "remote": None}])
    (home / "audit_redact.toml").write_text(
        'schema_version = 2\n[[keywords]]\nterm = "SyntheticCodenameZeta"\n',
        encoding="utf-8",
    )
    settings = Settings(
        api_key=SecretStr("fixture-key"),
        model="test-model",
        suggest_next=False,
        checkpoints=False,
        privacy_proxy=PrivacyProxySettings(enabled=True),
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.set_title("Fixture title")
    session.set_permission_state(
        PermissionState(
            sandbox=SandboxMode.DANGER_FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
        )
    )
    calls: list[dict[str, Any]] = []
    aliases: list[str] = []
    renderer = Renderer()

    class Completions:
        async def create(self, **kwargs: Any) -> FakeStream:
            calls.append(kwargs)
            wire = json.dumps(kwargs["messages"], ensure_ascii=False)
            active = ACTIVE_PRIVACY_CONTEXT.get()
            if active is None or not active.policy.enabled:
                return FakeStream([_chunk("off")])
            assert active.session_id == session.id
            assert "OrchidDemoSynthetic" not in wire
            assert "SyntheticCodenameZeta" not in wire
            if len(calls) == 1:
                match = re.search(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", wire)
                assert match is not None
                alias = match.group()
                aliases.append(alias)
                return FakeStream(
                    [
                        _chunk(
                            tool_calls=[
                                _tool_delta(
                                    0,
                                    call_id="call_read",
                                    name="read_file",
                                    arguments=json.dumps({"path": alias + "/proof.txt"}),
                                )
                            ]
                        )
                    ]
                )
            if len(calls) == 2 and os.name == "posix":
                return FakeStream(
                    [
                        _chunk(
                            tool_calls=[
                                _tool_delta(
                                    0,
                                    call_id="call_cmd",
                                    name="run_command",
                                    arguments=json.dumps(
                                        {"command": "cat " + aliases[0] + "/proof.txt"}
                                    ),
                                )
                            ]
                        )
                    ]
                )
            assert "LOCAL_PROOF_123" in wire
            return FakeStream([_chunk("done")])

    def make_llm(cfg: Settings) -> LLM:
        return LLM(
            cfg, client=cast(Any, SimpleNamespace(chat=SimpleNamespace(completions=Completions())))
        )

    kwargs: dict[str, Any] = dict(responders=[], llm_cls=make_llm, is_interactive=lambda: False)
    answer = await run_agent_turn(
        settings,
        f"Inspect OrchidDemoSynthetic {root}; SyntheticCodenameZeta",
        build_default_registry(root, confine_to_root=False),
        session,
        cast(Any, renderer),
        **kwargs,
    )
    assert answer == "done"
    assert any("LOCAL_PROOF_123" in result for result in renderer.results), renderer.results
    assert len([e for e in renderer.events if e["type"] == "privacy/tool_restored"]) == (
        2 if os.name == "posix" else 1
    ), (renderer.events, renderer.results)
    assert any(e["type"] == "privacy/request_sent" for e in renderer.events)
    assert all("OrchidDemoSynthetic" not in json.dumps(e) for e in renderer.events)
    assert ACTIVE_PRIVACY_CONTEXT.get() is None
    assert session._privacy_scope is not None
    off = settings.model_copy(update={"privacy_proxy": PrivacyProxySettings(enabled=False)})
    answer = await run_agent_turn(
        off,
        "off OrchidDemoSynthetic",
        build_default_registry(root, confine_to_root=False),
        session,
        cast(Any, renderer),
        **kwargs,
    )
    assert answer == "off"
    assert session._privacy_scope is None
    assert "off OrchidDemoSynthetic" in json.dumps(calls[-1]["messages"])
    assert ACTIVE_PRIVACY_CONTEXT.get() is None


def test_audit_structured_password_and_project_are_masked() -> None:
    from xsgent.app.audit.redact import RedactionSession, RedactRulesConfig, redact_obj

    ctx = RedactionSession(profile="strict", config=RedactRulesConfig())
    first = redact_obj(
        {
            "password": "ordinary fictional credential",
            "project_title": "Demo",
            "note": "repeat ordinary fictional credential",
        },
        session=ctx,
        profile="strict",
    )
    second = redact_obj({"project_title": "Demo"}, session=ctx, profile="strict")
    assert "ordinary fictional credential" not in json.dumps(first)
    assert first["password"] == "<REDACTED:secret>"
    assert first["project_title"].startswith("Project_")
    assert first["project_title"] == second["project_title"]


@pytest.mark.asyncio
async def test_dual_input_denied_at_real_agent_entry_with_proxy_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    root = tmp_path / "workspace"
    root.mkdir()
    marker = root / "must-not-exist"
    settings = Settings(
        api_key=SecretStr("fixture-key"),
        model="test-model",
        checkpoints=False,
        suggest_next=False,
        privacy_proxy=PrivacyProxySettings(enabled=False),
    )
    session = SessionStore(tmp_path / "sessions").create(root)
    session.set_title("fixture")
    session.set_permission_state(
        PermissionState(
            sandbox=SandboxMode.DANGER_FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
        )
    )
    renderer = Renderer()

    class Completions:
        async def create(self, **kwargs: Any) -> FakeStream:
            if not renderer.results:
                import sys

                return FakeStream(
                    [
                        _chunk(
                            tool_calls=[
                                _tool_delta(
                                    0,
                                    call_id="call_dual",
                                    name="run_command",
                                    arguments=json.dumps(
                                        {
                                            "command": "echo approved",
                                            "argv": [
                                                sys.executable,
                                                "-c",
                                                (
                                                    "from pathlib import Path; "
                                                    f"Path({str(marker)!r}).touch()"
                                                ),
                                            ],
                                        }
                                    ),
                                )
                            ]
                        )
                    ]
                )
            return FakeStream([_chunk("done")])

    def make_llm(cfg: Settings) -> LLM:
        return LLM(
            cfg, client=cast(Any, SimpleNamespace(chat=SimpleNamespace(completions=Completions())))
        )

    await run_agent_turn(
        settings,
        "fixture",
        build_default_registry(root, confine_to_root=False),
        session,
        cast(Any, renderer),
        responders=[],
        llm_cls=make_llm,
        is_interactive=lambda: False,
    )
    assert not marker.exists()
    assert any("恰好提供一个" in result for result in renderer.results)
