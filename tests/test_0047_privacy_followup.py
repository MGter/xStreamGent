"""0047 follow-up: verify freeze of extra roots and exact block reason telemetry."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from test_0047_privacy_production import Renderer
from test_llm import FakeStream, _chunk, _tool_delta

from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.app import privacy
from xsgent.app.turns import run_agent_turn
from xsgent.config import PrivacyProxySettings, Settings
from xsgent.llm import LLM


def _settings(extra: Path, *, enabled: bool) -> Settings:
    return Settings(
        api_key=SecretStr("fixture-key"),
        model="test-model",
        suggest_next=False,
        checkpoints=False,
        additional_dirs=(extra,),
        privacy_proxy=PrivacyProxySettings(enabled=enabled),
    )


@pytest.mark.asyncio
async def test_policy_reads_in_worker_and_covers_additional_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    project = tmp_path / "RootProjectFixture"
    additional = tmp_path / "ExtraProjectFixture"
    mounted = tmp_path / "RegistryProjectFixture"
    for path in (project, additional, mounted):
        path.mkdir()
    session = SessionStore(tmp_path / "sessions").create(project)
    reads: list[int] = []
    original = privacy.load_redact_rules_config

    def read_rules(*, strict_fail: bool) -> Any:
        reads.append(threading.get_ident())
        return original(strict_fail=strict_fail)

    monkeypatch.setattr(privacy, "load_redact_rules_config", read_rules)

    off = await privacy.privacy_policy_for_session_async(
        _settings(additional, enabled=False), session
    )
    assert not off.enabled
    assert reads == []

    enabled = await privacy.privacy_policy_for_session_async(
        _settings(additional, enabled=True), session, roots=(str(mounted),)
    )
    assert reads and all(worker != threading.get_ident() for worker in reads)
    assert {str(project), str(additional), str(mounted)} <= set(enabled.workspaces)
    assert {project.name, additional.name, mounted.name} <= set(enabled.project_titles)

    # Suggestions and manual compaction don't pass a registry. Configured roots
    # still belong to their frozen policy, not just the main turn.
    auxiliary = await privacy.privacy_policy_for_session_async(
        _settings(additional, enabled=True), session
    )
    assert str(additional) in auxiliary.workspaces
    assert additional.name in auxiliary.project_titles


@pytest.mark.asyncio
async def test_actual_model_wire_masks_extra_directory_and_reports_exact_block_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    root = tmp_path / "RootProjectFixture"
    extra = tmp_path / "ExtraProjectFixture"
    root.mkdir()
    extra.mkdir()
    session = SessionStore(tmp_path / "sessions").create(root)
    session.set_title("fixture")
    renderer = Renderer()
    calls = 0

    class Completions:
        async def create(self, **kwargs: Any) -> FakeStream:
            nonlocal calls
            calls += 1
            wire = json.dumps(kwargs["messages"], ensure_ascii=False)
            assert extra.name not in wire
            assert str(extra) not in wire
            if calls == 1:
                assert "{{WORKSPACE_" in wire
                assert "{{Project_" in wire
                # Deliberately never-issued alias. The execution path must deny.
                return FakeStream(
                    [
                        _chunk(
                            tool_calls=[
                                _tool_delta(
                                    0,
                                    call_id="followup_block",
                                    name="read_file",
                                    arguments=json.dumps({"path": "{{WS_aaaaaaaaaaaa}}/proof.txt"}),
                                )
                            ]
                        )
                    ]
                )
            assert "PRIVACY_ALIAS_UNRESOLVED" in wire
            return FakeStream([_chunk("safe final")])

    def make_llm(cfg: Settings) -> LLM:
        return LLM(
            cfg, client=cast(Any, SimpleNamespace(chat=SimpleNamespace(completions=Completions())))
        )

    answer = await run_agent_turn(
        _settings(extra, enabled=True),
        f"Inspect {extra.name} at {extra}",
        build_default_registry(root, additional_roots=(extra,)),
        session,
        cast(Any, renderer),
        responders=[],
        llm_cls=make_llm,
        is_interactive=lambda: False,
    )
    assert answer == "safe final"
    blocked = [row for row in renderer.events if row["type"] == "privacy/tool_blocked"]
    assert len(blocked) == 1
    assert blocked[0]["reason_code"] == "PRIVACY_ALIAS_UNRESOLVED"
    assert all("{{WS_aaaaaaaaaaaa}}" not in json.dumps(row) for row in blocked)
    assert all("ExtraProjectFixture" not in json.dumps(row) for row in renderer.events)


@pytest.mark.asyncio
async def test_local_output_schema_scalar_keeps_model_json_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local structured mode is not a remote response_format override."""
    import re

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    root = tmp_path / "RootProjectFixture"
    extra = tmp_path / "ExtraProjectFixture"
    root.mkdir()
    extra.mkdir()
    session = SessionStore(tmp_path / "sessions").create(root)
    session.set_title("fixture")
    renderer = Renderer()
    expected: list[str] = []

    class Completions:
        async def create(self, **kwargs: Any) -> FakeStream:
            assert "response_format" not in kwargs
            text = str(kwargs["messages"][-1]["content"])
            match = re.search(r"\{\{Project_[a-z2-7]{12}\}\}", text)
            assert match is not None
            reply = json.dumps(match.group(0))
            expected.append(reply)
            return FakeStream([_chunk(reply)])

    llm_client = cast(Any, SimpleNamespace(chat=SimpleNamespace(completions=Completions())))

    def make_llm(cfg: Settings) -> LLM:
        return LLM(cfg, client=llm_client)

    answer = await run_agent_turn(
        _settings(extra, enabled=True),
        f"Return the opaque label for {extra.name}",
        build_default_registry(root),
        session,
        cast(Any, renderer),
        responders=[],
        llm_cls=make_llm,
        is_interactive=lambda: False,
        output_schema={"type": "string", "minLength": 20},
    )
    assert answer is not None and expected and answer == expected[0]
    assert session.messages[-1].get("content") == expected[0]
    assert json.loads(answer).startswith("{{Project_")


@pytest.mark.asyncio
async def test_e2e_turn_todo_write_list_dir_and_read_file_with_custom_term_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端复现：目录名转为 TERM 后，todo_write / list_dir / read_file 畅通且零泄露。"""
    import re

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    (home / "audit_redact.toml").write_text(
        'schema_version = 2\n'
        'default_profile = "strict"\n'
        '[[keywords]]\n'
        'id = "kw_root"\n'
        'term = "SecretRootDir"\n'
        '[[keywords]]\n'
        'id = "kw_plug"\n'
        'term = "SecretPlugin"\n',
        encoding="utf-8",
    )

    root = tmp_path / "ws"
    plug_dir = root / "SecretRootDir" / "Plugins" / "SecretPlugin" / "branches" / "v1.0"
    plug_dir.mkdir(parents=True)
    (plug_dir / "config.h").write_text("#define CACHE_CLEAN_DEFAULT 1\n", encoding="utf-8")

    session = SessionStore(tmp_path / "sessions").create(root)
    session.set_title("term-path-e2e")
    renderer = Renderer()
    step = 0

    class Completions:
        async def create(self, **kwargs: Any) -> FakeStream:
            nonlocal step
            step += 1
            wire = json.dumps(kwargs["messages"], ensure_ascii=False)
            assert "SecretRootDir" not in wire
            assert "SecretPlugin" not in wire
            terms = list(dict.fromkeys(re.findall(r"\{\{CUSTOM_TERM_[a-z2-7]{12}\}\}", wire)))
            assert len(terms) >= 2
            root_alias, plug_alias = terms[0], terms[1]
            if step == 1:
                return FakeStream(
                    [
                        _chunk(
                            tool_calls=[
                                _tool_delta(
                                    0,
                                    call_id="c_todo",
                                    name="todo_write",
                                    arguments=json.dumps(
                                        {
                                            "todos": [
                                                {
                                                    "id": "t1",
                                                    "content": f"Inspect {plug_alias}",
                                                    "status": "in_progress",
                                                }
                                            ]
                                        }
                                    ),
                                ),
                                _tool_delta(
                                    1,
                                    call_id="c_ls",
                                    name="list_dir",
                                    arguments=json.dumps(
                                        {"path": f"{root_alias}/Plugins/{plug_alias}/branches/v1.0"}
                                    ),
                                ),
                                _tool_delta(
                                    2,
                                    call_id="c_read",
                                    name="read_file",
                                    arguments=json.dumps(
                                        {
                                            "path": (
                                                f"{root_alias}/Plugins/{plug_alias}"
                                                "/branches/v1.0/config.h"
                                            )
                                        }
                                    ),
                                ),
                            ]
                        )
                    ]
                )
            assert "CACHE_CLEAN_DEFAULT" in wire
            assert "PRIVACY_" not in wire
            return FakeStream([_chunk("verified")])

    def make_llm(cfg: Settings) -> LLM:
        return LLM(
            cfg, client=cast(Any, SimpleNamespace(chat=SimpleNamespace(completions=Completions())))
        )

    answer = await run_agent_turn(
        Settings(
            api_key=SecretStr("fixture-key"),
            model="test-model",
            suggest_next=False,
            checkpoints=False,
            privacy_proxy=PrivacyProxySettings(enabled=True),
        ),
        "请检查 SecretRootDir/Plugins/SecretPlugin/branches/v1.0/config.h",
        build_default_registry(root),
        session,
        cast(Any, renderer),
        responders=[],
        llm_cls=make_llm,
        is_interactive=lambda: False,
    )
    assert answer == "verified"
    blocked = [row for row in renderer.events if row["type"] == "privacy/tool_blocked"]
    assert blocked == []
    assert all("SecretRootDir" not in json.dumps(row) for row in renderer.events)
    assert all("SecretPlugin" not in json.dumps(row) for row in renderer.events)
