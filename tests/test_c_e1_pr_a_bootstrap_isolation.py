"""PR A tests (C-E1-A): AGENTS.md bootstrap isolation, serialized prompt check, and canary."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from xsgent.agent.prompt_assembly import _project_note
from xsgent.project_context import (
    DISABLE_AGENTS_MD_BOOTSTRAP_ENV,
    agents_md_bootstrap_note,
    is_agents_md_bootstrap_disabled,
    project_instructions_note,
)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

import paired_benchmark as pb  # type: ignore[import-not-found]  # noqa: E402
import run as eval_run  # type: ignore[import-not-found]  # noqa: E402


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)


def test_strict_boolean_parsing_for_bootstrap_disable_flag() -> None:
    assert is_agents_md_bootstrap_disabled({}) is False
    for truthy in ("1", "true", "TRUE", "yes", "On", "  1 "):
        assert is_agents_md_bootstrap_disabled({DISABLE_AGENTS_MD_BOOTSTRAP_ENV: truthy}) is True
    for non_truthy in ("", "0", "false", "no", "off", "2", "maybe", "disabled"):
        assert (
            is_agents_md_bootstrap_disabled({DISABLE_AGENTS_MD_BOOTSTRAP_ENV: non_truthy}) is False
        )


def test_bootstrap_note_default_vs_eval_disabled_and_existing_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.delenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, raising=False)

    # Default production behavior: git repo without AGENTS.md gets bootstrap note
    note_default = agents_md_bootstrap_note(repo)
    assert note_default is not None
    assert "# AGENTS.md first" in note_default

    # Eval disabled: no bootstrap note
    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "1")
    assert agents_md_bootstrap_note(repo) is None
    assert _project_note(repo, depth=0) is None

    # Weak/invalid value must NOT disable bootstrap
    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "maybe")
    assert agents_md_bootstrap_note(repo) is not None

    # Existing AGENTS.md is STILL read and injected even when bootstrap is disabled
    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "1")
    (repo / "AGENTS.md").write_text("Project rule: keep interfaces minimal.\n", encoding="utf-8")
    loaded = project_instructions_note(repo)
    assert loaded is not None
    assert "keep interfaces minimal" in loaded
    assembled = _project_note(repo, depth=0)
    assert assembled is not None
    assert "keep interfaces minimal" in assembled
    assert "# AGENTS.md first" not in assembled


def test_remote_workspace_rejects_bootstrap_disable_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "1")
    fake_registry = SimpleNamespace(remote=object())
    with pytest.raises(RuntimeError, match="XSGENT_DISABLE_AGENTS_MD_BOOTSTRAP"):
        _project_note(tmp_path, depth=0, registry=fake_registry)  # type: ignore[arg-type]


def test_build_eval_subprocess_env_overrides_user_env_without_mutating_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "0")
    monkeypatch.setenv("XSGENT_BRANCH_REQUIRE_VERIFIER_CHECKS", "1")
    env_single = eval_run.build_eval_subprocess_env(
        tmp_path / "home",
        model="synthetic-model",
        reasoning_effort="high",
        require_verifier_checks=False,
    )
    # Global os.environ untouched
    assert os.environ[DISABLE_AGENTS_MD_BOOTSTRAP_ENV] == "0"
    assert env_single[DISABLE_AGENTS_MD_BOOTSTRAP_ENV] == "1"
    assert env_single["XSGENT_BRANCH_REQUIRE_VERIFIER_CHECKS"] == "0"
    assert env_single["XSGENT_MODEL"] == "synthetic-model"
    assert env_single["XSGENT_REASONING_EFFORT"] == "high"

    env_strict = eval_run.build_eval_subprocess_env(
        tmp_path / "home",
        require_verifier_checks=True,
    )
    assert env_strict[DISABLE_AGENTS_MD_BOOTSTRAP_ENV] == "1"
    assert env_strict["XSGENT_BRANCH_REQUIRE_VERIFIER_CHECKS"] == "1"


def test_serialized_system_prompt_has_no_agents_md_first_and_checker_still_blocks_agents_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.permissions import PermissionState, SandboxMode
    from xsgent.prompt import build_system_prompt

    task_dir = ROOT / "evals" / "tasks" / "cpp-config-crlf"
    task = eval_run.load_task(task_dir)
    ws = tmp_path / "work"
    eval_run.prepare_workspace(task, ws)

    monkeypatch.setenv(DISABLE_AGENTS_MD_BOOTSTRAP_ENV, "1")
    project_note = _project_note(ws, depth=0)
    system_prompt = build_system_prompt(
        PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE),
        project_note=project_note,
    )
    assert "# AGENTS.md first" not in system_prompt

    # Negative canary: creating AGENTS.md must STILL fail check_allowed_changes
    (ws / "AGENTS.md").write_text("# unwanted\n", encoding="utf-8")
    res = eval_run.run_check(task, ws, "")
    assert res.passed is False
    assert "AGENTS.md" in res.output


def test_experiment_fingerprint_records_bootstrap_disabled_and_rejects_old_checkpoint() -> None:
    task = eval_run.load_task(ROOT / "evals" / "tasks" / "cpp-config-crlf")
    fp = pb.build_experiment_fingerprint(
        [task],
        model="synthetic-model",
        reasoning_effort="high",
        permission_mode="workspace-write",
        repeat=1,
    )
    assert fp["agents_md_bootstrap_disabled"] is True

    old_fp = {k: v for k, v in fp.items() if k != "agents_md_bootstrap_disabled"}
    old_ckpt = {
        "fingerprint": old_fp,
        "results_by_strategy": {"single": [], "swarm_verified": []},
    }
    with pytest.raises(ValueError, match="agents_md_bootstrap_disabled"):
        pb._validate_resume_checkpoint(
            old_ckpt,
            fingerprint=fp,
            strategies=["single", "swarm_verified"],
        )
