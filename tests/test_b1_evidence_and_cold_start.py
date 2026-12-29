"""设计 0030 B1（P1-1/P1-2）：任务边界、证据复用与冷启动归因。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from _runtime_factories import make_agent, make_branch_engine

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import (
    AcceptanceItem,
    BranchSpec,
    BranchTurnResult,
    EvidenceLedger,
    describe_task_boundary,
)
from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.app.audit.context_roi import (
    analyze_prefix_and_cold_starts,
    summarize_cache_miss_reasons,
)
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TurnComplete


def test_task_boundary_lists_deliverables_verification_and_split_hint() -> None:
    items = (AcceptanceItem(id="a1", statement="通过测试", evidence="uv run pytest -q"),)
    text = describe_task_boundary(
        deliverables=["src/a.py", "tests/test_a.py"],
        acceptance_items=items,
        description="实现模块",
    )
    assert "任务边界" in text
    assert "src/a.py" in text and "tests/test_a.py" in text
    assert "a1 通过测试" in text and "uv run pytest -q" in text
    assert "⚠ 写范围较大" not in text
    wide = describe_task_boundary(deliverables=["a/x.py", "b/y.py", "c/z.py", "d/w.py"])
    assert "⚠ 写范围较大" in wide


async def test_engine_spawn_prompt_includes_task_boundary(tmp_path: Path) -> None:
    """任务派发起点指令列出交付物、验证入口与可独立交接边界。"""
    prompts: list[str] = []

    async def runner(handle: Any, prompt: str, messages: list[Any]) -> BranchTurnResult:
        prompts.append(prompt)
        return BranchTurnResult(status="completed", answer="完成")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
    )
    handle = engine.spawn_handle(
        BranchSpec(
            name="impl",
            description="实现模块",
            prompt="完成实现",
            write_scopes=("src/a.py",),
            acceptance="通过测试",
            acceptance_items=(AcceptanceItem(id="a1", statement="断言成立", evidence="pytest -q"),),
        )
    )
    await engine.wait([handle.snapshot.branch_id], until="done", timeout_seconds=2)
    await engine.aclose()
    assert prompts
    assert "任务边界" in prompts[0]
    assert "src/a.py" in prompts[0] and "a1 断言成立" in prompts[0]
    assert "pytest -q" in prompts[0]


def test_evidence_reuse_revalidation_and_blocks(tmp_path: Path) -> None:
    """相同内容且接收方有权限才复用引用；脏树/版本漂移/越界/权限不足拒绝。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    ledger = EvidenceLedger()
    record = ledger.record(
        workspace=str(ws),
        path="a.txt",
        ref="read_file:call-1",
        line_range=(1, 2),
        permission_scope="workspace_write",
        source_run="run-1",
    )
    payload = record.to_dict()
    assert payload["workspace"] == str(ws)
    assert payload["version_digest"] and payload["line_range"] == [1, 2]
    assert payload["permission_scope"] == "workspace_write"
    assert payload["source_run"] == "run-1"
    ok = ledger.reuse(
        record.evidence_id,
        workspace=str(ws),
        root=ws,
        permission_scope="workspace_write",
    )
    assert ok["ok"] is True
    assert "a.txt:1-2" in ok["reference"] and "read_file:call-1" in ok["reference"]
    assert "content" not in ok and "source" not in ok  # 只共享引用，不注入源码
    denied = ledger.reuse(
        record.evidence_id, workspace=str(ws), root=ws, permission_scope="read_only"
    )
    assert denied["ok"] is False and denied["reason"] == "permission_denied"
    wrong_ws = ledger.reuse(
        record.evidence_id,
        workspace=str(tmp_path / "other"),
        root=ws,
        permission_scope="danger_full_access",
    )
    assert wrong_ws["reason"] == "workspace_mismatch"
    # 版本漂移（内容变化）
    (ws / "a.txt").write_text("changed\n", encoding="utf-8")
    drift = ledger.reuse(
        record.evidence_id, workspace=str(ws), root=ws, permission_scope="workspace_write"
    )
    assert drift["ok"] is False and drift["reason"] == "version_drift"
    # 软链接越界
    (ws / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (ws / "link.txt").symlink_to(outside)
    link_record = ledger.record(
        workspace=str(ws), path="link.txt", permission_scope="workspace_write"
    )
    escape = ledger.reuse(
        link_record.evidence_id,
        workspace=str(ws),
        root=ws,
        permission_scope="workspace_write",
    )
    assert escape["ok"] is False and escape["reason"] == "symlink_escape"


def test_evidence_reuse_rejects_dirty_tree(tmp_path: Path) -> None:
    """工作树变脏时拒绝复用证据。"""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)
    ledger = EvidenceLedger()
    record = ledger.record(workspace=str(tmp_path), path="a.txt", ref="r1")
    (tmp_path / "other.txt").write_text("untracked\n", encoding="utf-8")
    dirty = ledger.reuse(
        record.evidence_id,
        workspace=str(tmp_path),
        root=tmp_path,
        permission_scope="workspace_write",
    )
    assert dirty["ok"] is False and dirty["reason"] == "dirty_tree"


def test_engine_share_and_reuse_evidence(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    engine = make_branch_engine(parent_session_id="root", root=tmp_path)
    handle = SimpleNamespace(current_run_id="run-9")
    record = engine.share_evidence(
        cast(Any, handle), path="a.txt", ref="read_file:c9", line_range=(1, 1)
    )
    assert record.source_run == "run-9"
    reused = engine.reuse_evidence(
        record.evidence_id, permission_scope="workspace_write", root=tmp_path
    )
    assert reused["ok"] is True and reused["reference"].startswith("[证据 ")


def test_cold_start_attribution_taxonomy_and_large_zero_cache() -> None:
    """区分首次/换路由/工具变化/系统前缀变化/压缩/空闲过期/未知，并单列缺失缓存信息。"""
    tz = "+08:00"
    events: list[dict[str, Any]] = [
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t0",
            "model": "m",
            "at": f"2026-12-25T10:00:00{tz}",
            "usage": {"prompt_tokens": 150000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t1",
            "model": "n",
            "at": f"2026-12-25T10:00:10{tz}",
            "gap_ms": 10000,
            "usage": {"prompt_tokens": 5000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t2",
            "model": "n",
            "at": f"2026-12-25T10:00:20{tz}",
            "gap_ms": 10000,
            "prefix_changed": True,
            "prefix_changed_sections": ["tools"],
            "usage": {"prompt_tokens": 6000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t3",
            "model": "n",
            "at": f"2026-12-25T10:00:30{tz}",
            "gap_ms": 10000,
            "prefix_changed": True,
            "prefix_changed_sections": ["system"],
            "usage": {"prompt_tokens": 7000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t4",
            "model": "n",
            "at": f"2026-12-25T10:01:30{tz}",
            "gap_ms": 60000,
            "usage": {"prompt_tokens": 8000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t5",
            "model": "n",
            "at": f"2026-12-25T10:12:00{tz}",
            "gap_ms": 630000,
            "usage": {"prompt_tokens": 9000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t6",
            "model": "n",
            "at": f"2026-12-25T10:12:10{tz}",
            "gap_ms": 10000,
            "usage": {"prompt_tokens": 10000, "cached_tokens": 0},
        },
        {
            "purpose": "main",
            "status": "ok",
            "turn_id": "t7",
            "model": "n",
            "at": f"2026-12-25T10:12:20{tz}",
            "gap_ms": 10000,
            "usage": {"prompt_tokens": 11000},
        },
    ]
    context_events = [
        {"type": "compaction/decided", "outcome": "done", "at": f"2026-12-25T10:01:00{tz}"}
    ]
    result = analyze_prefix_and_cold_starts(events, context_events=context_events)
    attr = result["cold_start_attribution"]
    assert attr == {
        "first": 1,
        "route_switch": 1,
        "tools_changed": 1,
        "system_prefix_changed": 1,
        "compaction": 1,
        "idle_expiry": 1,
        "unknown": 1,
    }
    assert len(result["zero_cache_large"]) == 1
    assert result["zero_cache_large"][0]["prompt_tokens"] == 150000
    assert result["zero_cache_large"][0]["attribution"] == "first"
    assert result["missing_cache_info_count"] == 1
    summary = summarize_cache_miss_reasons(result, events)
    assert summary["cold_start_attribution"]["compaction"] == 1
    assert summary["zero_cache_large_count"] == 1
    assert summary["missing_cache_info_count"] == 1


class _NoopLLM:
    model_name = "test-model"

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        yield TurnComplete(AssistantTurn("完成"))


async def test_tool_order_stable_and_revoked_tools_not_exposed(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """同会话工具顺序稳定；权限切换或工具撤销立即反映到 schema（不命中旧缓存）。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = make_agent(
        llm=cast(LLM, _NoopLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        names1 = [t["function"]["name"] for t in agent._turn_tools(session)]
        names2 = [t["function"]["name"] for t in agent._turn_tools(session)]
        assert names1 == names2  # 稳定顺序
        write_tool = next(
            t for t in agent._turn_tools(session) if t["function"]["name"] == "write_file"
        )

        def _props(tool: Any) -> dict[str, Any]:
            fn = cast(dict[str, Any], tool["function"])
            params = cast(dict[str, Any], fn.get("parameters", {}))
            return cast(dict[str, Any], params.get("properties", {}))

        props = _props(write_tool)
        assert "sandbox_permissions" in props
        # 切换权限：danger 不再公布升权字段，立即生效
        session.set_permission_state(
            PermissionState(
                sandbox=SandboxMode.DANGER_FULL_ACCESS, approval=session.permission.approval
            )
        )
        write_danger = next(
            t for t in agent._turn_tools(session) if t["function"]["name"] == "write_file"
        )
        assert "sandbox_permissions" not in _props(write_danger)
        # 撤销的工具不再暴露（即使会话权限未变也应立即失效缓存）
        agent._registry = agent._registry.fork(include=lambda t: t.read_only)
        names3 = [t["function"]["name"] for t in agent._turn_tools(session)]
        assert "write_file" not in names3 and "read_file" in names3
    finally:
        await agent.aclose()
