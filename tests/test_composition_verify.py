"""设计 0028 §8：worktree_apply 合入后组合验证测试。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.runner import ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.tools import ToolContext, ToolRegistry
from xsgent.agent.worktrees import WorktreeStore
from xsgent.llm import ToolCall


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".xsgent/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _prepared_worktree(repo: Path, name: str = "wt-comp") -> WorktreeStore:
    store = WorktreeStore(repo)
    rec = store.create(name, write_scopes=["src/a.py"])
    (Path(rec.path) / "src" / "a.py").write_text("value = 2\n", encoding="utf-8")
    store.finish(rec.id, "done")
    return store


def _trusted_fixture_executor(argv: list[str], root: Path, timeout: float) -> RawExecution:
    """测试专用的显式完整权限；生产调用者不能从模型参数选择此权限。"""
    ctx = ToolContext(
        root=root, policy=SandboxExecutionPolicy(
            mode=SandboxMode.DANGER_FULL_ACCESS, workspace_root=root,
        ),
    )
    return asyncio.run(SandboxedRunner().run(ExecSpec("fixture", "test", argv, timeout), ctx))


def test_worktree_apply_runs_composition_command(tmp_path: Path) -> None:
    """配置组合验证命令时 apply 成功后执行并记录报告/证据/前后 HEAD。"""
    repo = _init_repo(tmp_path)
    store = _prepared_worktree(repo)
    result = store.apply(
        "wt-comp",
        verify_command=f"{sys.executable} -c 'print(\"composed\")'",
        verify_executor=_trusted_fixture_executor,
    )
    assert result["applied"] is True
    assert result["ok"] is True
    comp = result["composition_check"]
    assert comp is not None
    assert comp["attempted"] is True
    assert comp["status"] == "passed"
    assert comp["exit_code"] == 0
    assert comp["report_id"]
    assert comp["evidence_ref"] == "out-1"
    assert comp["before_head"] and comp["before_head"] == comp["after_head"]
    assert comp["worktrees"] == ["wt-comp"]
    assert comp["dirty"] is True  # apply 写入工作区但未提交
    # 结果落盘到 worktree 记录
    saved = store.resolve("wt-comp").composition_check
    assert saved is not None
    assert saved["status"] == "passed"


def test_worktree_apply_composition_failure_keeps_checkpoint(tmp_path: Path) -> None:
    """组合验证失败时保留改动与 checkpoint，返回 ok=false 与可执行的 next_action。"""
    repo = _init_repo(tmp_path)
    store = _prepared_worktree(repo)
    result = store.apply(
        "wt-comp",
        verify_command=f"{sys.executable} -c 'raise SystemExit(3)'",
        verify_executor=_trusted_fixture_executor,
    )
    assert result["applied"] is True
    assert result["ok"] is False
    comp = result["composition_check"]
    assert comp is not None
    assert comp["attempted"] is True
    assert comp["status"] == "failed"
    assert comp["exit_code"] == 3
    assert comp["checkpoint"]
    assert "组合验证未通过" in (result["next_action"] or "")
    # 不自动回滚：主工作区改动仍在
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "value = 2\n"


def test_worktree_apply_without_command_returns_reminder(tmp_path: Path) -> None:
    """未配置命令时不执行组合验证，但返回结构化提醒且不写 composition 事件。"""
    repo = _init_repo(tmp_path)
    store = _prepared_worktree(repo)
    result = store.apply("wt-comp")
    assert result["applied"] is True
    assert result["ok"] is True
    comp = result["composition_check"]
    assert comp is not None
    assert comp["attempted"] is False
    assert comp["status"] is None
    assert "未配置组合验证命令" in (comp["reason"] or "")


def test_worktree_apply_composition_shared_layer_reminder(tmp_path: Path) -> None:
    """未配置命令但触及共享核心层时返回高优先级 next_action。"""
    repo = _init_repo(tmp_path)
    (repo / "docs" / "harness").mkdir(parents=True)
    (repo / "docs" / "harness" / "module-map.toml").write_text(
        '[module.core]\npath = "src"\nlayer = "L1"\nshared_core = true\n'
        'verify = ["echo ok"]\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "map"], cwd=repo, check=True)
    store = _prepared_worktree(repo)
    result = store.apply("wt-comp")
    comp = result["composition_check"]
    assert comp is not None
    assert comp["attempted"] is False
    assert comp["shared_layer_hits"] == ["core"]
    assert "共享核心层" in (comp["reason"] or "")
    assert "组合验证命令" in (result["next_action"] or "")


async def test_agent_worktree_apply_emits_composition_telemetry(tmp_path: Path) -> None:
    """Agent 的 worktree_apply 工具在组合验证后写入 worktree/composition_verified 遥测。"""
    repo = _init_repo(tmp_path)
    _prepared_worktree(repo)
    sessions = SessionStore(tmp_path / "sessions")
    session = sessions.create(cwd=repo)
    agent = make_agent(
        llm=object(),  # type: ignore[arg-type]
        registry=ToolRegistry(repo),
        approval_service=ApprovalService(session, []),
        worktree_post_apply_cmd=f"{sys.executable} -c 'print(1)'",
    )
    try:
        call = ToolCall(
            id="c1",
            name="worktree_apply",
            arguments=json.dumps({"worktree_id": "wt-comp"}),
        )
        raw = await agent._run_worktree_tool(call, session)
        data = json.loads(raw)
        assert data["composition_check"]["status"] == "denied"
        assert data["applied"] is True and data["ok"] is False
    finally:
        await agent.aclose()

    events = sessions.read_events(session.id)
    comp_events = [e for e in events if e.get("type") == "worktree/composition_verified"]
    assert comp_events
    assert comp_events[-1]["ok"] is False
    assert comp_events[-1]["status"] == "denied"
    assert comp_events[-1]["worktrees"] == ["wt-comp"]
    assert comp_events[-1]["exit_code"] is None
    assert "print(1)" in comp_events[-1]["command"]
    # 未配置命令时不应产生组合验证事件（只在 attempted=true 时写入）
    assert len(comp_events) == 1

def test_worktree_verify_without_authorized_executor_stays_denied(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = _prepared_worktree(repo)
    result = store.apply("wt-comp", verify_command=f"{sys.executable} -c 'print(123)'")
    assert result["applied"] is True and result["ok"] is False
    assert result["composition_check"]["status"] == "denied"
    assert result["composition_check"]["exit_code"] is None

async def test_agent_uses_same_policy_for_successful_composition(
    tmp_path: Path, monkeypatch,
) -> None:
    from typing import cast

    from xsgent.agent.sandbox_linux import SandboxProvider

    repo = _init_repo(tmp_path)
    _prepared_worktree(repo)
    session = SessionStore(tmp_path / "sessions").create(cwd=repo)
    provider = cast(SandboxProvider, object())
    registry = ToolRegistry(repo, provider=provider)
    agent = make_agent(
        llm=object(),  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session, []),
    )
    observed = []

    async def run(self, spec, context):
        observed.append((spec, context))
        return RawExecution(argv=spec.argv, cwd=str(context.root), exit_code=0, stdout="ok")

    monkeypatch.setattr(SandboxedRunner, "run", run)
    try:
        result = await agent._run_worktree_tool(
            ToolCall("apply", "worktree_apply", json.dumps({
                "worktree_id": "wt-comp", "verify_command": "echo ok",
            })), session,
        )
        assert json.loads(result)["composition_check"]["status"] == "passed"
        assert len(observed) == 1
        spec, context = observed[0]
        assert spec.argv == ["echo", "ok"]
        assert context.provider is provider
        assert context.effective_policy.mode is session.permission.sandbox
        assert context.effective_policy.workspace_root == repo.resolve()
        assert context.effective_policy.session_id == session.id
    finally:
        await agent.aclose()
