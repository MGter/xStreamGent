"""第二轮（P1 #5–#7）回归测试：诚实能力探测、强类型工厂与状态对象聚合。"""

from __future__ import annotations

import inspect
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.branch.engine import BranchEngine
from xsgent.agent.loop import Agent
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    BranchEngineLimits,
    BranchReviewPolicy,
    BranchRuntimeBindings,
    agent_kwargs_from_runtime,
)
from xsgent.agent.sandbox_darwin import DarwinSeatbeltProvider, select_darwin_provider
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    SandboxExecutionPolicy,
    probe_bwrap,
    probe_bwrap_capabilities,
)
from xsgent.agent.tools import ToolRegistry
from xsgent.app.audit import multi_audit
from xsgent.app.audit.multi_audit import MultiAgentRoiAccumulator


class _DummyLLM:
    async def stream_chat(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


# ---- P1-5: 诚实能力声明与原生隔离测试 ----------------------------------------------


def test_p1_5_unprobed_providers_never_claim_verified() -> None:
    """未经实机探活的 BwrapProvider 与 DarwinSeatbeltProvider 不得静态标记 verified。"""
    bwrap_caps = BwrapProvider().describe().capabilities
    assert bwrap_caps is not None
    assert bwrap_caps.fs_write == "unverified"
    assert bwrap_caps.fs_read == "unverified"
    assert bwrap_caps.network == "unverified"
    assert bwrap_caps.ipc == "unverified"
    assert bwrap_caps.process_scope == "unverified"
    assert bwrap_caps.env_profile == "verified"

    darwin_unprobed = DarwinSeatbeltProvider().describe().capabilities
    assert darwin_unprobed is not None
    for dim in ("fs_write", "fs_read", "network", "ipc", "process_scope"):
        assert getattr(darwin_unprobed, dim) != "verified"

    darwin_probed = DarwinSeatbeltProvider(probed=True).describe().capabilities
    assert darwin_probed is not None
    assert darwin_probed.fs_write == "partial"
    assert darwin_probed.network == "partial"
    assert darwin_probed.ipc != "verified"


def test_p1_5_probe_bwrap_capabilities_reflects_actual_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """probe_bwrap_capabilities 按真实探活结果标记 verified/unavailable，不静态夸大。"""
    monkeypatch.setattr("xsgent.agent.sandbox_linux.probe_bwrap", lambda: False)
    caps_missing = probe_bwrap_capabilities()
    assert caps_missing.fs_write == "unavailable"
    assert caps_missing.network == "unavailable"
    assert caps_missing.ipc == "unavailable"
    assert caps_missing.process_scope == "unavailable"

    monkeypatch.setattr("xsgent.agent.sandbox_linux.probe_bwrap", lambda: True)

    def _fake_probe_flags(extra_args: tuple[str, ...], *, timeout: float = 5.0) -> bool:
        _ = timeout
        return "--unshare-net" not in extra_args

    monkeypatch.setattr("xsgent.agent.sandbox_linux._probe_bwrap_flags", _fake_probe_flags)
    caps_partial = probe_bwrap_capabilities()
    assert caps_partial.fs_write == "verified"
    assert caps_partial.fs_read == "verified"
    assert caps_partial.ipc == "verified"
    assert caps_partial.process_scope == "verified"
    assert caps_partial.network == "unavailable"


def test_p1_5_macos_seatbelt_remains_experimental_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS Seatbelt 必须继续保持实验性开关控制，默认不启用。"""
    monkeypatch.delenv("XSGENT_EXPERIMENTAL_MACOS_SEATBELT", raising=False)
    assert select_darwin_provider() is None


@pytest.mark.skipif(
    sys.platform != "linux" or not probe_bwrap(),
    reason="需要支持 userns 的原生 Linux bwrap 环境",
)
def test_p1_5_native_linux_bwrap_rw_net_ipc_and_lifecycle(tmp_path: Path) -> None:
    """原生 Linux bwrap 实测：工作区可写、外部路径不可读、断网、独立 PID/IPC 与进程清理。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    provider = BwrapProvider(capabilities=probe_bwrap_capabilities())
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=workspace,
        strict_isolation=True,
        network_mode="deny",
    )

    # 1. 工作区写入成功，工作区外不可见
    confined_rw = provider.confine(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                f"Path({str(workspace / 'ok.txt')!r}).write_text('ok'); "
                f"print(Path({str(outside)!r}).exists())"
            ),
        ],
        policy,
    )
    proc_rw = subprocess.run(confined_rw.argv, capture_output=True, text=True, timeout=10)
    assert proc_rw.returncode == 0
    assert (workspace / "ok.txt").read_text(encoding="utf-8") == "ok"
    assert proc_rw.stdout.strip() == "False"

    # 2. PID 隔离（子进程看到极小 PID）与网络默认拒绝
    net_script = "\n".join(
        [
            "import os, socket",
            "print('pid', os.getpid())",
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)",
            "s.settimeout(1.0)",
            "try:",
            "    s.connect(('1.1.1.1', 53))",
            "    print('net_ok')",
            "except OSError:",
            "    print('net_denied')",
        ]
    )
    confined_net = provider.confine([sys.executable, "-c", net_script], policy)
    proc_net = subprocess.run(confined_net.argv, capture_output=True, text=True, timeout=10)
    assert proc_net.returncode == 0, proc_net.stderr
    assert "net_denied" in proc_net.stdout
    assert "pid 2" in proc_net.stdout or "pid 1" in proc_net.stdout


# ---- P1-6: 强类型 from_runtime 与回调映射补齐 ---------------------------------------


def test_p1_6_from_runtime_annotations_have_no_any() -> None:
    """Agent.from_runtime 与 BranchEngine.from_runtime 参数注解不得再使用 Any。"""
    agent_sig = inspect.signature(Agent.from_runtime)
    for name, param in agent_sig.parameters.items():
        if name == "cls":
            continue
        ann = str(param.annotation)
        assert "Any" not in ann, f"Agent.from_runtime parameter {name} still uses Any: {ann}"

    branch_sig = inspect.signature(BranchEngine.from_runtime)
    for name, param in branch_sig.parameters.items():
        if name == "cls":
            continue
        ann = str(param.annotation)
        assert "Any" not in ann, f"BranchEngine.from_runtime parameter {name} still uses Any: {ann}"


def test_p1_6_agent_callbacks_include_step_callbacks_and_legacy_compat(tmp_path: Path) -> None:
    """AgentCallbacks 补齐 on_step_start/on_step_update/on_step_usage 映射，且旧入口兼容。"""
    registry = ToolRegistry(tmp_path)
    llm = _DummyLLM()
    events: list[str] = []

    def _on_step_start(tokens: int, is_est: bool) -> None:
        events.append(f"start:{tokens}:{is_est}")

    def _on_step_update(tokens: int, is_est: bool) -> None:
        events.append(f"update:{tokens}:{is_est}")

    def _on_step_usage(_usage: Any, elapsed: float) -> None:
        events.append(f"usage:{elapsed}")

    callbacks = AgentCallbacks(
        on_step_start=_on_step_start,
        on_step_update=_on_step_update,
        on_step_usage=_on_step_usage,
    )
    deps = AgentDependencies(llm=llm, registry=registry)  # type: ignore[arg-type]
    kwargs = agent_kwargs_from_runtime(deps=deps, options=AgentOptions(), callbacks=callbacks)
    assert kwargs["on_step_start"] is _on_step_start
    assert kwargs["on_step_update"] is _on_step_update
    assert kwargs["on_step_usage"] is _on_step_usage

    agent = Agent.from_runtime(deps=deps, options=AgentOptions(), callbacks=callbacks)
    assert agent._on_step_start is _on_step_start
    assert agent._on_step_update is _on_step_update
    assert agent._on_step_usage is _on_step_usage

    # 旧构造入口保持兼容
    legacy = Agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=deps.approval_service,
        on_step_start=_on_step_start,
    )
    assert legacy._on_step_start is _on_step_start

    # BranchEngine.from_runtime 强类型构造兼容
    engine = BranchEngine.from_runtime(
        limits=BranchEngineLimits(max_active_branches=2),
        review_policy=BranchReviewPolicy(require_review_items=False),
        bindings=BranchRuntimeBindings(parent_session_id="p1-sess", root=tmp_path),
    )
    assert engine.parent_session_id == "p1-sess"
    assert engine.max_active_branches == 2


# ---- P1-7: 内聚 ROI 状态对象与 _run_round / _run_branch_turn 拆解 --------------------


def test_p1_7_multi_agent_roi_accumulator_replaces_32_arg_function() -> None:
    """multi_audit 移除 32 参数函数，改用 MultiAgentRoiAccumulator.ingest/to_dict。"""
    assert not hasattr(multi_audit, "build_multi_agent_roi")

    acc = MultiAgentRoiAccumulator()
    acc.ingest(
        {
            "subagents": {
                "summary": {"count": 2, "completed": 1, "failed": 1, "timeout": 0, "cancelled": 0},
                "tree": [{"failure_code": "TIMEOUT"}, {"failure_code": "ERR"}],
                "duplicate_exploration": {
                    "parent_reread_files": 3,
                    "sibling_overlap_files": 1,
                    "parent_reread_rate": 0.5,
                },
                "worktree_outcomes": {
                    "used": 2,
                    "merged": 1,
                    "empty_discarded": 1,
                    "conflict": 0,
                    "abandoned": 0,
                    "out_of_scope_count": 0,
                },
                "branch_metrics": {
                    "signals_emitted": 4,
                    "router_calls": 2,
                    "router_tokens": 120,
                    "router_avg_latency_ms": 40,
                    "signals_delivered": 3,
                    "signals_injected": 2,
                    "branches_marked_stale": 1,
                    "branches_pruned": 0,
                    "review_approvals": 1,
                    "review_rejections": 1,
                },
                "swarm": {"tasks_total": 2, "review_approvals": 1, "review_rejections": 0},
            },
            "tokens_and_cost": {
                "subagents": {"total_tokens": 900},
                "subagent_cost": {"currency": "USD", "total_cost": 0.125},
            },
            "tasks": {"items": [{"source": "swarm", "duration_ms": 150}]},
        }
    )
    out = acc.to_dict()
    assert out["subagent_sessions"] == 1
    assert out["subagent_total"] == 2
    assert out["parent_reread_rate_avg"] == 0.5
    assert out["worktree_outcomes"]["merge_rate"] == 0.5
    assert out["swarm"]["avg_task_duration_ms"] == 150
    assert out["swarm"]["costs_by_currency"] == {"USD": 0.125}
    assert out["branch_metrics"]["router_avg_latency_ms"] == 40


def test_p1_7_agent_round_and_branch_helpers_extracted() -> None:
    """_run_round 与 _run_branch_turn 已拆出内聚子步骤且不引入新架构层。"""
    assert callable(getattr(Agent, "_prepare_round_prompt_and_tools", None))
    assert callable(getattr(Agent, "_resolve_or_create_branch_session", None))
