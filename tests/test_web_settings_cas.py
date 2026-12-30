"""Production entrypoint regressions for the shared settings persistence domain."""

from __future__ import annotations

import base64
import json
import multiprocessing
import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.settings_cas import (
    SettingsConflictError,
    SettingsRecoveryRequired,
    compute_settings_revision,
    run_settings_cas_transaction,
    settings_recovery_status,
)
from xsgent.config import Settings
from xsgent.web.hub import Client, Hub
from xsgent.web.hub_types import HubError


def _writer(root: str, revision: str, label: str, barrier: Any, queue: Any) -> None:
    directory = Path(root)
    barrier.wait(timeout=15)
    try:
        run_settings_cas_transaction(
            lambda: (directory / "tui-settings.json").write_text(label),
            expected_revision=revision,
            operation_id=label,
            request_payload=label,
            config_dir=directory,
        )
    except SettingsConflictError:
        queue.put((label, "conflict"))
    else:
        queue.put((label, "committed"))


def test_real_processes_serialize_same_revision(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    revision = compute_settings_revision(tmp_path)
    processes = [
        ctx.Process(target=_writer, args=(str(tmp_path), revision, label, barrier, queue))
        for label in ("a", "b")
    ]
    for process in processes:
        process.start()
    try:
        outcomes = dict(queue.get(timeout=30) for _ in processes)
        assert sorted(outcomes.values()) == ["committed", "conflict"]
        winner = next(label for label, state in outcomes.items() if state == "committed")
        assert (tmp_path / "tui-settings.json").read_text() == winner
    finally:
        for process in processes:
            process.join(timeout=3)
            if process.is_alive():
                process.terminate()
                process.join(timeout=3)
        queue.close()


@pytest.fixture
def two_hubs(tmp_path: Path) -> tuple[Hub, Hub]:
    settings = Settings(api_key=SecretStr("test"), model="original")
    return tuple(
        Hub(settings=settings, root=tmp_path, store=SessionStore(tmp_path / f"session-{i}"))
        for i in (1, 2)
    )  # type: ignore[return-value]


async def test_web_stale_hub_reads_fresh_disk_and_cannot_clobber(two_hubs: tuple[Hub, Hub]):
    a, b = two_hubs
    client = Client()
    av = await a.handle(client, "settings.get", {})
    bv = await b.handle(client, "settings.get", {})
    assert av["settingsRevision"] == bv["settingsRevision"]

    payload = dict(av, model="new-model", disabledSkills=[], operationId="save-a")
    saved = await a.handle(client, "settings.save", payload)
    assert saved["settingsRevision"] != av["settingsRevision"]
    assert saved["operationId"] == "save-a"
    duplicate = await a.handle(client, "settings.save", payload)
    assert duplicate["deduplicated"] is True
    assert duplicate["settingsRevision"] == saved["settingsRevision"]
    with pytest.raises(HubError) as mismatch:
        await a.handle(client, "settings.save", dict(payload, model="different"))
    assert mismatch.value.extra["code"] == "SETTINGS_OPERATION_MISMATCH"

    with pytest.raises(HubError) as stale:
        await b.handle(client, "settings.save", dict(bv, model="stale", disabledSkills=[]))
    assert stale.value.extra["code"] == "SETTINGS_CONFLICT"
    fresh = await b.handle(client, "settings.get", {"operationId": "save-a"})
    assert fresh["model"] == "new-model"
    assert fresh["settingsRevision"] == saved["settingsRevision"]
    assert fresh["committedOperation"]["revision"] == saved["settingsRevision"]
    without_revision = dict(fresh)
    del without_revision["settingsRevision"]
    with pytest.raises(HubError) as missing:
        await b.handle(client, "settings.save", without_revision)
    assert missing.value.extra["code"] == "SETTINGS_REVISION_REQUIRED"


async def test_network_failure_keeps_persistent_recovery_gate(
    two_hubs: tuple[Hub, Hub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = two_hubs
    client = Client()
    old = await a.handle(client, "settings.get", {})
    from xsgent.web.ops import settings as web_settings

    def fail(_config):
        raise OSError("injected write failure")

    monkeypatch.setattr(web_settings, "save_web_network_config", fail)
    with pytest.raises(HubError) as failure:
        await a.handle(client, "settings.save", dict(old, model="changed", disabledSkills=[]))
    assert failure.value.extra["code"] == "SETTINGS_RECOVERY_REQUIRED"
    assert a.settings.model == "original"
    with pytest.raises(HubError) as recovery:
        await b.handle(client, "settings.get", {})
    assert recovery.value.extra["code"] == "SETTINGS_RECOVERY_REQUIRED"
    with pytest.raises(SettingsRecoveryRequired):
        compute_settings_revision()


def test_fingerprint_uses_actual_persistent_file_names(tmp_path: Path) -> None:
    for name in (
        "tui-settings.json",
        "tui-keys.json",
        "skills.json",
        "web-search.json",
        "web-network.json",
        "identity.json",
        "providers.json",
        "SOUL.md",
        "USER.md",
    ):
        old = compute_settings_revision(tmp_path)
        (tmp_path / name).write_text("new")
        assert compute_settings_revision(tmp_path) != old


def test_partial_write_retains_private_backup_and_blocks_until_exact_restore(tmp_path: Path):
    target = tmp_path / "identity.json"
    target.write_bytes(b"old")
    rev = compute_settings_revision(tmp_path)

    def partial():
        target.write_bytes(b"new")
        raise OSError("injected")

    with pytest.raises(OSError):
        run_settings_cas_transaction(partial, expected_revision=rev, config_dir=tmp_path)
    backup = tmp_path / ".settings_cas_backup.json"
    if os.name != "nt":
        assert backup.stat().st_mode & 0o777 == 0o600
    assert settings_recovery_status(tmp_path) == {
        "pending": True,
        "backupAvailable": True,
        "changedFiles": ["identity.json"],
    }
    with pytest.raises(SettingsRecoveryRequired):
        compute_settings_revision(tmp_path)
    # Operator restores exact old snapshot after reviewing external changes.
    recovered = json.loads(backup.read_text())["files_base64"]["identity.json"]
    target.write_bytes(base64.b64decode(recovered))
    assert compute_settings_revision(tmp_path) == rev
    assert not backup.exists()
    assert settings_recovery_status(tmp_path) == {"pending": False}


def _crashing_writer(home: str) -> None:
    root = Path(home)

    def write_then_exit():
        (root / "identity.json").write_text("partially changed")
        os._exit(23)

    run_settings_cas_transaction(write_then_exit, config_dir=root)


def test_process_death_does_not_clear_pending_intent(tmp_path: Path):
    target = tmp_path / "identity.json"
    target.write_text("initial")
    rev = compute_settings_revision(tmp_path)
    proc = multiprocessing.get_context("spawn").Process(
        target=_crashing_writer, args=(str(tmp_path),)
    )
    proc.start()
    proc.join(timeout=15)
    if proc.is_alive():
        proc.terminate()
        proc.join(timeout=3)
    assert proc.exitcode == 23
    assert settings_recovery_status(tmp_path)["changedFiles"] == ["identity.json"]
    with pytest.raises(SettingsRecoveryRequired):
        compute_settings_revision(tmp_path)
    target.write_text("initial")
    assert compute_settings_revision(tmp_path) == rev


async def test_context_only_save_preserves_other_current_settings(
    two_hubs: tuple[Hub, Hub],
) -> None:
    a, b = two_hubs
    client = Client()
    snapshot = await a.handle(client, "settings.get", {})
    await a.handle(
        client,
        "settings.save",
        dict(
            snapshot,
            model="current-model",
            userName="Current User",
            suggestNext=False,
            orchestrationPreset="planner_executor",
            operationId="full-before-context",
        ),
    )
    fresh = await b.handle(client, "settings.get", {})
    await b.handle(
        client,
        "settings.save",
        {
            "expectedRevision": fresh["settingsRevision"],
            "operationId": "context-only",
            "modelContextProfiles": {"default/current-model": {"window_tokens": 256000}},
        },
    )
    after = await a.handle(client, "settings.get", {})
    assert after["model"] == "current-model"
    assert after["userName"] == "Current User"
    assert after["suggestNext"] is False
    assert after["orchestrationPreset"] == "planner_executor"
    assert after["modelContextProfiles"]["default/current-model"]["window_tokens"] == 256000
