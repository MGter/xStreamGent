"""工具链阶段 3「恢复与复用」测试：检查点、租约代次、失败回放熔断、外部操作核对与分叉比较。

全部在 ``tmp_path`` 临时 git 仓库里完成，时间可注入，验收/回放可注入 fake，
不依赖网络、真实等待或本机 ruff/pyright。
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.toolchain.checkpoint import (
    ERR_CHECKPOINT_POSITION,
    ERR_CHECKPOINT_STALE,
    CheckpointError,
    CheckpointManager,
)
from xsgent.agent.toolchain.fork import (
    ERR_FORK_ACCEPTANCE_MISMATCH,
    ForkError,
    ForkManager,
    ForkOutcome,
)
from xsgent.agent.toolchain.lease import (
    ERR_LEASE_EXPIRED,
    ERR_LEASE_HELD,
    ERR_LEASE_HOLDER_MISMATCH,
    ERR_LEASE_STALE_EPOCH,
    LeaseError,
    TaskLeaseManager,
)
from xsgent.agent.toolchain.queue_tools import MergeQueueSubmitArgs, register_queue_tools
from xsgent.agent.toolchain.recovery_tools import (
    CheckpointCreateArgs,
    CheckpointForkArgs,
    CheckpointListArgs,
    CheckpointRestoreArgs,
    ExternalOpCheckArgs,
    FailureReplayArgs,
    TaskLeaseAcquireArgs,
    TaskLeaseRenewArgs,
    TaskLeaseStatusArgs,
    TaskLeaseValidateArgs,
    register_recovery_tools,
)
from xsgent.agent.toolchain.replay import (
    ExternalOperationManager,
    FailureReplayManager,
    FailureSample,
    ReplayError,
    ReplayOutcome,
    build_signature,
)
from xsgent.agent.tools import ToolContext, ToolRegistry


def _git(repo: Path, *args: str) -> str:
    """在临时仓库执行 git 命令并返回标准输出。"""
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return proc.stdout


def _init_git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """构造带初始提交的确定性临时 git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@localhost")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _commit_branch(repo: Path, branch: str, files: dict[str, str | None], message: str) -> str:
    """切出分支提交改动后切回原分支，返回候选提交哈希。"""
    base_branch = _git(repo, "branch", "--show-current").strip()
    _git(repo, "checkout", "-q", "-b", branch)
    _write_files(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", base_branch)
    return sha


class FakeClock:
    """可推进的确定性时钟。"""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


_BASE_FILES = {
    "app.py": "print('v1')\n",
    "pyproject.toml": "[tool.x]\nname = 'v1'\n",
    "contracts/spec.json": '{"version": 1}\n',
}


# ---------------------------------------------------------------------------
# 检查点：三位置创建、持久化与恢复核对
# ---------------------------------------------------------------------------


def test_checkpoint_creates_at_three_positions_and_persists(tmp_path: Path) -> None:
    """契约确认 / 独立验证通过 / 集成失败三个位置均可创建检查点并原子持久化。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    head = _git(repo, "rev-parse", "HEAD").strip()
    _write_files(repo, {"app.py": "print('dirty')\n"})
    manager = CheckpointManager(repo)

    first = manager.create(
        "contract_confirmed",
        task_id="summary-v2",
        contract={"task_id": "summary-v2", "acceptance": ["C1", "C2"]},
        completed_checks=["diagnose:ruff"],
        failure_samples=[
            {
                "test": "tests/test_render.py::test_c2",
                "message": "超时被误报为通过",
                "evidence_ref": "out-17",
            }
        ],
        remaining_budget={"tokens": 1200, "turns": 2, "time_seconds": 90},
        open_questions=["传输层是否丢失超时字段？"],
        critical_inputs=["contracts/spec.json"],
        adapters=["ruff", "pytest"],
        tool_versions={"ruff": "0.6.0"},
    )
    assert first.checkpoint_id == "cp-0001"
    assert first.candidate_commit == head
    assert first.has_uncommitted_changes is True
    assert "print('dirty')" in first.uncommitted_patch
    assert first.verification_environment["snapshot"].startswith("candidate-")
    assert len(first.verification_environment["config_fingerprint"]) == 64
    assert first.verification_environment["tool_versions"] == {"ruff": "0.6.0"}
    assert first.completed_checks[0].name == "diagnose:ruff"
    assert first.failure_samples[0].evidence_ref == "out-17"
    assert first.evidence_refs == ["out-17"]
    assert first.remaining_budget.tokens == 1200
    assert first.open_questions == ["传输层是否丢失超时字段？"]
    assert first.critical_fingerprint["entries"]["contracts/spec.json"]
    assert (repo / ".xsgent" / "checkpoints" / "cp-0001.json").is_file()

    # 恢复干净工作区后创建第二个检查点：明确声明无未提交变更
    _write_files(repo, {"app.py": "print('v1')\n"})
    second = manager.create("independent_verification_passed", task_id="summary-v2")
    assert second.checkpoint_id == "cp-0002"
    assert second.has_uncommitted_changes is False
    assert second.uncommitted_patch == ""
    assert any("无尚未提交的必要变更" in note for note in second.notes)

    third = manager.create(
        "integration_failed",
        failure_samples=[{"test": "tests/test_e2e.py::test_c2", "message": "显示未发现问题"}],
    )
    assert third.checkpoint_id == "cp-0003"
    assert third.failure_samples[0].test == "tests/test_e2e.py::test_c2"

    listed = manager.list()
    assert [item["checkpoint_id"] for item in listed] == ["cp-0001", "cp-0002", "cp-0003"]
    loaded = manager.store.load("cp-0001")
    assert loaded.position == "contract_confirmed"
    assert loaded.candidate_commit == head

    with pytest.raises(CheckpointError) as exc:
        manager.create("unknown_position")  # type: ignore[arg-type]
    assert exc.value.code == ERR_CHECKPOINT_POSITION


def test_checkpoint_restore_detects_code_config_dependency_and_preserves_evidence(
    tmp_path: Path,
) -> None:
    """恢复前核对代码/配置/依赖；任一变化标记需重建，但失败样例与证据不丢失。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    manager = CheckpointManager(repo)
    checkpoint = manager.create(
        "integration_failed",
        task_id="summary-v2",
        completed_checks=[{"name": "verify:pytest", "passed": False, "evidence_ref": "out-21"}],
        failure_samples=[
            {
                "test": "tests/test_e2e.py::test_c2_timeout",
                "message": "工具超时却显示未发现问题",
                "evidence_ref": "out-17",
                "command": "pytest -q tests/test_e2e.py::test_c2_timeout",
            }
        ],
        remaining_budget={"tokens": 800, "turns": 2},
        open_questions=["中间序列化是否丢弃状态字段？"],
        critical_inputs=["contracts/spec.json"],
        adapters=["pytest"],
    )
    checkpoint_id = checkpoint.checkpoint_id

    fresh = manager.restore(checkpoint_id)
    assert fresh["status"] == "recoverable"
    assert fresh["recoverable"] is True
    assert fresh["needs_rebuild"] is False
    assert fresh["checks"]["code"]["unchanged"] is True
    assert fresh["checks"]["config"]["unchanged"] is True
    assert fresh["checks"]["dependencies"]["unchanged"] is True
    evidence = fresh["evidence"]
    assert evidence["failure_samples"][0]["message"] == "工具超时却显示未发现问题"
    assert evidence["failure_samples"][0]["evidence_ref"] == "out-17"
    assert "out-17" in evidence["evidence_refs"]
    assert evidence["completed_checks"][0]["name"] == "verify:pytest"
    assert evidence["open_questions"] == ["中间序列化是否丢弃状态字段？"]
    assert evidence["remaining_budget"]["tokens"] == 800

    # 配置变化：配置指纹改变，需重建，证据仍保留
    _write_files(repo, {"pyproject.toml": "[tool.x]\nname = 'v2'\n"})
    config_report = manager.restore(checkpoint_id)
    assert config_report["status"] == "needs_rebuild"
    assert config_report["checks"]["config"]["unchanged"] is False
    assert any("配置已变化" in reason for reason in config_report["reasons"])
    assert config_report["evidence"]["failure_samples"][0]["test"] == (
        "tests/test_e2e.py::test_c2_timeout"
    )
    _write_files(repo, {"pyproject.toml": _BASE_FILES["pyproject.toml"]})

    # 依赖变化：critical_inputs 内容变化，指出具体变化文件
    _write_files(repo, {"contracts/spec.json": '{"version": 2}\n'})
    dep_report = manager.restore(checkpoint_id)
    assert dep_report["status"] == "needs_rebuild"
    assert dep_report["checks"]["dependencies"]["unchanged"] is False
    assert "contracts/spec.json" in dep_report["checks"]["dependencies"]["changed_files"]
    assert any("关键依赖已变化" in reason for reason in dep_report["reasons"])
    assert dep_report["evidence"]["failure_samples"][0]["evidence_ref"] == "out-17"
    _write_files(repo, {"contracts/spec.json": _BASE_FILES["contracts/spec.json"]})

    # 工作区未提交代码变化：diff 与检查点不一致
    _write_files(repo, {"app.py": "print('uncommitted')\n"})
    dirty_report = manager.restore(checkpoint_id)
    assert dirty_report["status"] == "needs_rebuild"
    assert dirty_report["checks"]["code"]["unchanged"] is False
    assert any("工作区 diff" in reason for reason in dirty_report["reasons"])
    _write_files(repo, {"app.py": _BASE_FILES["app.py"]})

    # 已提交代码变化：HEAD 不一致
    _write_files(repo, {"app.py": "print('v3')\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "code change")
    head_report = manager.restore(checkpoint_id)
    assert head_report["status"] == "needs_rebuild"
    assert head_report["checks"]["code"]["unchanged"] is False
    assert any("当前 HEAD" in reason for reason in head_report["reasons"])
    assert head_report["evidence"]["failure_samples"][0]["message"] == ("工具超时却显示未发现问题")

    with pytest.raises(CheckpointError) as exc:
        manager.restore(checkpoint_id, require_recoverable=True)
    assert exc.value.code == ERR_CHECKPOINT_STALE


# ---------------------------------------------------------------------------
# 任务租约与代次
# ---------------------------------------------------------------------------


def test_task_lease_reassigns_after_expiry_and_rejects_stale_epoch_writes(
    tmp_path: Path,
) -> None:
    """子 Agent 退出后租约到期重新分配且代次递增；旧代次/过期写入被明确拒收。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    leases = TaskLeaseManager(repo, clock=clock, lease_seconds=60)

    first = leases.acquire("task-1", "agent-a")
    assert first.epoch == 1
    assert first.lease_id.startswith("lease-")
    assert first.expires_at == "2026-01-01T00:01:00+00:00"

    with pytest.raises(LeaseError) as busy:
        leases.acquire("task-1", "agent-b")
    assert busy.value.code == ERR_LEASE_HELD

    clock.advance(30)
    renewed = leases.renew("task-1", first.lease_id, "agent-a", first.epoch, ttl_seconds=60)
    assert renewed.expires_at == "2026-01-01T00:01:30+00:00"

    # 子 Agent 退出后时间流逝，租约过期
    clock.advance(61)
    with pytest.raises(LeaseError) as expired:
        leases.validate("task-1", first.lease_id, "agent-a", first.epoch)
    assert expired.value.code == ERR_LEASE_EXPIRED

    second = leases.acquire("task-1", "agent-b")
    assert second.epoch == 2
    assert second.lease_id != first.lease_id

    # 旧代次实例的新写入被拒收
    with pytest.raises(LeaseError) as stale:
        leases.validate("task-1", first.lease_id, "agent-a", first.epoch)
    assert stale.value.code == ERR_LEASE_STALE_EPOCH
    assert "拒绝旧代次 epoch=1 的新写入" in stale.value.message

    with pytest.raises(LeaseError) as mismatch:
        leases.validate("task-1", second.lease_id, "agent-a", second.epoch)
    assert mismatch.value.code == ERR_LEASE_HOLDER_MISMATCH

    assert leases.validate("task-1", second.lease_id, "agent-b", second.epoch).epoch == 2

    # 写入检查点时同样校验代次：旧实例被拒，新持有者成功
    manager = CheckpointManager(repo, clock=clock, lease_manager=leases)
    with pytest.raises(LeaseError) as stale_write:
        manager.create(
            "contract_confirmed",
            task_id="task-1",
            lease={
                "task_id": "task-1",
                "lease_id": first.lease_id,
                "holder": "agent-a",
                "epoch": 1,
            },
        )
    assert stale_write.value.code == ERR_LEASE_STALE_EPOCH
    saved = manager.create(
        "contract_confirmed",
        task_id="task-1",
        lease={
            "task_id": "task-1",
            "lease_id": second.lease_id,
            "holder": "agent-b",
            "epoch": 2,
        },
    )
    assert saved.lease is not None and saved.lease.epoch == 2
    assert manager.list()[0]["checkpoint_id"] == saved.checkpoint_id

    status = leases.status("task-1", now=clock.now)
    assert status["leases"]["task-1"]["epoch"] == 2
    assert status["leases"]["task-1"]["holder"] == "agent-b"

    # 主动释放后下一次领取继续递增代次
    leases.release("task-1", second.lease_id, "agent-b", second.epoch)
    third = leases.acquire("task-1", "agent-c")
    assert third.epoch == 3


async def test_merge_queue_submit_validates_task_lease_epoch(tmp_path: Path) -> None:
    """提交候选时校验租约代次：旧代次被拒，当前代次通过。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    base = _git(repo, "rev-parse", "HEAD").strip()
    candidate = _commit_branch(repo, "cand", {"app.py": "print('cand')\n"}, "candidate")
    leases = TaskLeaseManager(repo)
    first = leases.acquire("task-1", "agent-a", ttl_seconds=60)
    leases.release("task-1", first.lease_id, "agent-a", first.epoch)
    second = leases.acquire("task-1", "agent-b", ttl_seconds=60)
    assert second.epoch == 2

    registry = ToolRegistry(root=repo)
    register_queue_tools(registry)
    submit_tool = registry.get("merge_queue_submit")
    assert submit_tool is not None
    context = ToolContext(root=repo, spill_dir=tmp_path / "spill")
    contract = {
        "task_id": "task-1",
        "goal": "候选提交租约校验",
        "base_commit": base,
        "contract": "execution-result-v2",
        "write_scope": ["app.py"],
        "acceptance": ["C1"],
    }
    stale = json.loads(
        await submit_tool.handler(
            MergeQueueSubmitArgs(
                contract=contract,
                candidate_commit=candidate,
                lease_id=first.lease_id,
                holder="agent-a",
                epoch=1,
            ),
            context,
        )
    )
    assert stale["ok"] is False
    assert stale["error"]["code"] == ERR_LEASE_STALE_EPOCH

    accepted = json.loads(
        await submit_tool.handler(
            MergeQueueSubmitArgs(
                contract=contract,
                candidate_commit=candidate,
                lease_id=second.lease_id,
                holder="agent-b",
                epoch=2,
            ),
            context,
        )
    )
    assert accepted["ok"] is True
    assert accepted["task_id"] == "task-1"


# ---------------------------------------------------------------------------
# 失败样例回放与重复失败熔断
# ---------------------------------------------------------------------------


async def test_failure_replay_pauses_on_repeat_without_new_evidence_and_continues_with_new(
    tmp_path: Path,
) -> None:
    """回放命中同一失败特征；无新证据重复出现暂停重试，新证据出现后恢复。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    clock = FakeClock(datetime(2026, 1, 2, tzinfo=UTC))
    manager = FailureReplayManager(repo, clock=clock)
    signature = build_signature(
        "tests/test_render.py::test_c2_timeout",
        exit_code=1,
        output="\x1b[31mFAILED tests/test_render.py::test_c2_timeout - assert timeout\x1b[0m\n",
        rule="failed",
    )
    sample = FailureSample(
        case="tests/test_render.py::test_c2_timeout",
        command="pytest -q tests/test_render.py::test_c2_timeout",
        environment={"python": "3.12", "snapshot": "candidate-abc"},
        signature=signature,
        evidence_ref="out-3",
    )
    calls = 0

    async def failing_executor(item: FailureSample) -> ReplayOutcome:
        nonlocal calls
        calls += 1
        assert item.environment["snapshot"] == "candidate-abc"
        return ReplayOutcome(
            passed=False,
            exit_code=1,
            output="  FAILED   tests/test_render.py::test_c2_timeout   -   assert timeout\n",
            rule="failed",
        )

    first = await manager.replay(
        sample,
        failing_executor,
        evidence=["log-1"],
        excluded_hypotheses=["执行器未写入超时状态"],
        remaining_budget={"tokens": 900, "turns": 3},
    )
    assert first.matched is True
    assert first.allowed is True
    assert first.paused is False
    assert first.occurrences == 1
    assert calls == 1

    # 同一失败再次出现且没有新证据 → 暂停自动重试，返回最小案例/已排除假设/剩余预算
    second = await manager.replay(
        sample,
        failing_executor,
        evidence=["log-1"],
        remaining_budget={"tokens": 600, "turns": 2},
    )
    assert second.matched is True
    assert second.allowed is False
    assert second.paused is True
    assert second.action == "pause_retry"
    assert second.occurrences == 2
    assert second.minimal_sample.case == "tests/test_render.py::test_c2_timeout"
    assert "执行器未写入超时状态" in second.excluded_hypotheses
    assert second.remaining_budget == {"tokens": 600, "turns": 2}
    assert "暂停自动重试" in second.reason

    # 新证据出现后才允许继续重试
    third = await manager.replay(
        sample,
        failing_executor,
        evidence=["log-2"],
        excluded_hypotheses=["解析器丢失状态字段"],
        remaining_budget={"tokens": 500, "turns": 1},
    )
    assert third.matched is True
    assert third.allowed is True
    assert third.paused is False
    assert third.occurrences == 3
    assert "新证据" in third.reason
    assert "解析器丢失状态字段" in third.excluded_hypotheses
    assert calls == 3

    # 重放不再复现同一失败特征 → 允许继续完整验证
    async def passing_executor(item: FailureSample) -> ReplayOutcome:
        del item
        return ReplayOutcome(passed=True, exit_code=0, output="1 passed")

    recovered = await manager.replay(sample, passing_executor, evidence=["fix-1"])
    assert recovered.matched is False
    assert recovered.action == "not_reproduced"
    assert recovered.allowed is True

    # 持久化重载后记录仍在
    reloaded = FailureReplayManager(repo).record_failure(
        sample, evidence=["log-1"], remaining_budget={"tokens": 400}
    )
    assert reloaded.occurrences == 4
    assert reloaded.allowed is False
    assert reloaded.paused is True


def test_failure_signature_is_stable_against_output_noise() -> None:
    """失败特征只取决于用例名 + 退出码 + 规范化关键错误行/规则。"""
    base = build_signature(
        "tests/test_a.py::test_x",
        exit_code=1,
        output="noise\n  AssertionError:  boom  \n",
        rule="failed",
    )
    noisy = build_signature(
        "tests/test_a.py::test_x",
        exit_code=1,
        output="\x1b[33mAssertionError: boom\x1b[0m\n",
        rule="failed",
    )
    assert base.fingerprint() == noisy.fingerprint()
    assert base.matches(noisy)
    different_exit = build_signature(
        "tests/test_a.py::test_x", exit_code=2, output="AssertionError: boom", rule="failed"
    )
    different_rule = build_signature(
        "tests/test_a.py::test_x", exit_code=1, output="AssertionError: boom", rule="error"
    )
    different_case = build_signature(
        "tests/test_a.py::test_y", exit_code=1, output="AssertionError: boom", rule="failed"
    )
    assert not base.matches(different_exit)
    assert not base.matches(different_rule)
    assert not base.matches(different_case)


# ---------------------------------------------------------------------------
# 外部操作核对
# ---------------------------------------------------------------------------


def test_external_operation_queries_status_and_never_auto_replays_non_idempotent(
    tmp_path: Path,
) -> None:
    """未确认外部操作先查询实际状态；无法确认停止重放；非幂等操作不自动重放。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    clock = FakeClock(datetime(2026, 1, 3, tzinfo=UTC))
    manager = ExternalOperationManager(repo, clock=clock)

    published = manager.record_issued(
        "publish", "release-page", description="发布版本公告", idempotent=False
    )
    assert published.status == "unconfirmed"
    assert published.can_auto_replay is False

    unknown = manager.check(published.operation_id, lambda op: "unknown")
    assert unknown.action == "stop_replay_report_uncertainty"
    assert unknown.allowed_replay is False
    assert unknown.uncertain is True
    assert "停止重放并报告不确定性" in unknown.reason

    # 查询函数缺失或抛异常同样按无法确认处理
    offline = manager.check(published.operation_id, None)
    assert offline.uncertain is True
    assert offline.allowed_replay is False

    def broken_query(op: Any) -> str:
        del op
        raise RuntimeError("network down")

    assert manager.check(published.operation_id, broken_query).uncertain is True

    # 查询确认未生效，但操作非幂等且无去重 → 不得自动重放
    not_applied = manager.check(published.operation_id, lambda op: "not_applied")
    assert not_applied.action == "no_auto_replay"
    assert not_applied.allowed_replay is False
    assert not_applied.uncertain is False
    assert "非幂等" in not_applied.reason

    # 可证明幂等 → 允许安全重放
    idempotent = manager.record_issued("db_write", "users/1", idempotent=True)
    replay_idem = manager.check(idempotent.operation_id, lambda op: "not_applied")
    assert replay_idem.action == "replay_allowed"
    assert replay_idem.allowed_replay is True
    assert "幂等" in replay_idem.reason

    # 有可靠去重键 → 允许安全重放
    deduped = manager.record_issued("notify", "email", dedupe_key="msg-42")
    replay_dedup = manager.check(deduped.operation_id, lambda op: "not_applied")
    assert replay_dedup.action == "replay_allowed"
    assert replay_dedup.allowed_replay is True
    assert "可靠去重" in replay_dedup.reason

    # 查询确认已生效 → 不重放；之后再次核对直接返回已确认
    applied = manager.record_issued("publish", "another-page")
    confirmed = manager.check(applied.operation_id, lambda op: "applied")
    assert confirmed.action == "confirmed_no_replay"
    assert confirmed.allowed_replay is False
    assert confirmed.uncertain is False
    assert confirmed.operation.status == "confirmed"
    again = manager.check(applied.operation_id, None)
    assert again.action == "already_confirmed"
    assert again.allowed_replay is False

    reloaded = ExternalOperationManager(repo)
    status = reloaded.status(applied.operation_id)
    assert status["operations"][applied.operation_id]["status"] == "confirmed"
    with pytest.raises(ReplayError):
        reloaded.check("op-missing", None)


# ---------------------------------------------------------------------------
# 从同一检查点分叉比较路径
# ---------------------------------------------------------------------------


async def test_fork_from_checkpoint_compares_paths_with_same_acceptance_criteria(
    tmp_path: Path,
) -> None:
    """同一检查点分叉多路径，用同一套验收条件比较；不允许中途更换验收标准。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    path_a = _commit_branch(repo, "path-a", {"app.py": "print('a')\n"}, "path a")
    path_b = _commit_branch(repo, "path-b", {"app.py": "print('b')\n"}, "path b")
    checkpoints = CheckpointManager(repo)
    checkpoint = checkpoints.create(
        "independent_verification_passed",
        task_id="task-1",
        contract={"task_id": "task-1", "acceptance": ["C1", "C2"]},
    )
    manager = ForkManager(repo)
    session = manager.fork(
        checkpoint.checkpoint_id,
        acceptance=["C1", "C2"],
        criteria={"strict": True},
        paths=[
            {"label": "path-a", "candidate_commit": path_a},
            {"label": "path-b", "candidate_commit": path_b},
        ],
    )
    assert session.acceptance == ["C1", "C2"]
    assert len(session.acceptance_fingerprint) == 64
    assert [item.candidate_commit for item in session.paths] == [path_a, path_b]

    seen: list[tuple[str, list[str], dict[str, Any], str]] = []

    async def runner(request: Any) -> ForkOutcome:
        seen.append(
            (
                request.path.label,
                list(request.acceptance_items),
                dict(request.criteria),
                request.acceptance_fingerprint,
            )
        )
        if request.path.label == "path-b":
            return ForkOutcome(
                passed=True,
                summary="C1/C2 均通过",
                item_results={"C1": True, "C2": True},
                details={"acceptance_fingerprint": request.acceptance_fingerprint},
            )
        return ForkOutcome(
            passed=False,
            summary="C2 失败",
            item_results={"C1": True, "C2": False},
            failures=[{"test": "tests/test_e2e.py::test_c2", "message": "误报为未发现问题"}],
            details={"acceptance_fingerprint": request.acceptance_fingerprint},
        )

    comparison = await manager.compare(checkpoint.checkpoint_id, runner)
    assert comparison.same_criteria is True
    assert len(seen) == 2
    for _, items, criteria, fingerprint in seen:
        assert items == ["C1", "C2"]
        assert criteria == {"strict": True}
        assert fingerprint == comparison.acceptance_fingerprint
    assert comparison.selected_path_id == "path-2"
    assert comparison.passed_paths == ["path-2"]
    assert comparison.failed_paths == ["path-1"]
    by_label = {item.label: item for item in comparison.paths}
    assert by_label["path-b"].state == "passed"
    assert by_label["path-a"].state == "failed"
    assert by_label["path-a"].result["failures"][0]["test"] == "tests/test_e2e.py::test_c2"

    # 同一检查点更换验收条件被拒绝（不作弊）
    with pytest.raises(ForkError) as mismatch:
        manager.fork(checkpoint.checkpoint_id, acceptance=["C1"], criteria={"strict": True})
    assert mismatch.value.code == ERR_FORK_ACCEPTANCE_MISMATCH

    # 验收器若宣称使用了不同验收标准指纹，结果判为不合法
    async def cheating_runner(request: Any) -> ForkOutcome:
        if request.path.label == "path-a":
            return ForkOutcome(passed=True, details={"acceptance_fingerprint": "cheated"})
        return ForkOutcome(passed=False)

    cheated = await manager.compare(checkpoint.checkpoint_id, cheating_runner)
    assert cheated.same_criteria is False
    states = {item.label: item.state for item in cheated.paths}
    assert states["path-a"] == "error"
    assert cheated.selected_path_id is None

    reloaded = ForkManager(repo).report(checkpoint.checkpoint_id)
    assert len(reloaded.paths) == 2
    assert reloaded.acceptance == ["C1", "C2"]


# ---------------------------------------------------------------------------
# 工具入口
# ---------------------------------------------------------------------------


async def test_recovery_tools_registration_and_handlers(tmp_path: Path) -> None:
    """阶段 3 工具注册完整，检查点/租约/回放/外部操作/分叉处理器串联可运行。"""
    repo = _init_git_repo(tmp_path, _BASE_FILES)
    registry = ToolRegistry(root=repo)
    register_recovery_tools(registry)
    expected = [
        "checkpoint_create",
        "checkpoint_restore",
        "checkpoint_list",
        "task_lease_acquire",
        "task_lease_renew",
        "task_lease_validate",
        "task_lease_status",
        "failure_replay",
        "external_op_check",
        "checkpoint_fork",
    ]
    for name in expected:
        assert registry.get(name) is not None
    context = ToolContext(root=repo, spill_dir=tmp_path / "spill")

    acquire_tool = registry.get("task_lease_acquire")
    validate_tool = registry.get("task_lease_validate")
    renew_tool = registry.get("task_lease_renew")
    status_tool = registry.get("task_lease_status")
    create_tool = registry.get("checkpoint_create")
    list_tool = registry.get("checkpoint_list")
    restore_tool = registry.get("checkpoint_restore")
    replay_tool = registry.get("failure_replay")
    external_tool = registry.get("external_op_check")
    fork_tool = registry.get("checkpoint_fork")
    assert all(
        tool is not None
        for tool in (
            acquire_tool,
            validate_tool,
            renew_tool,
            status_tool,
            create_tool,
            list_tool,
            restore_tool,
            replay_tool,
            external_tool,
            fork_tool,
        )
    )
    assert acquire_tool and validate_tool and renew_tool and status_tool
    assert create_tool and list_tool and restore_tool
    assert replay_tool and external_tool and fork_tool

    lease_payload = json.loads(
        await acquire_tool.handler(
            TaskLeaseAcquireArgs(task_id="task-1", holder="agent-a", ttl_seconds=120), context
        )
    )
    assert lease_payload["ok"] is True
    lease = lease_payload["lease"]
    assert lease["epoch"] == 1

    validated = json.loads(
        await validate_tool.handler(
            TaskLeaseValidateArgs(
                task_id="task-1",
                lease_id=lease["lease_id"],
                holder="agent-a",
                epoch=1,
            ),
            context,
        )
    )
    assert validated["ok"] is True
    assert "租约有效" in validated["message"]

    renewed = json.loads(
        await renew_tool.handler(
            TaskLeaseRenewArgs(
                task_id="task-1",
                lease_id=lease["lease_id"],
                holder="agent-a",
                epoch=1,
                ttl_seconds=180,
            ),
            context,
        )
    )
    assert renewed["ok"] is True
    status_payload = json.loads(
        await status_tool.handler(TaskLeaseStatusArgs(task_id="task-1"), context)
    )
    assert status_payload["leases"]["task-1"]["ttl_seconds"] == 180

    created = json.loads(
        await create_tool.handler(
            CheckpointCreateArgs(
                position="integration_failed",
                task_id="task-1",
                lease_id=lease["lease_id"],
                holder="agent-a",
                epoch=1,
                failure_samples=[
                    {
                        "test": "tests/test_e2e.py::test_c2",
                        "message": "超时被误报为通过",
                        "evidence_ref": "out-17",
                    }
                ],
                remaining_budget={"tokens": 700, "turns": 2},
                open_questions=["序列化层是否丢了状态字段？"],
            ),
            context,
        )
    )
    assert created["ok"] is True
    checkpoint_id = created["checkpoint_id"]
    assert created["checkpoint"]["lease"]["epoch"] == 1

    listed = json.loads(await list_tool.handler(CheckpointListArgs(), context))
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["checkpoints"][0]["checkpoint_id"] == checkpoint_id

    restored = json.loads(
        await restore_tool.handler(CheckpointRestoreArgs(checkpoint_id=checkpoint_id), context)
    )
    assert restored["ok"] is True
    assert restored["status"] == "recoverable"
    assert restored["evidence"]["failure_samples"][0]["test"] == "tests/test_e2e.py::test_c2"
    assert "tests/test_e2e.py::test_c2" in restored["summary_text"]

    sample: dict[str, Any] = {
        "case": "tests/test_render.py::test_c2_timeout",
        "signature": {
            "case": "tests/test_render.py::test_c2_timeout",
            "exit_code": 1,
            "error_line": "FAILED tests/test_render.py::test_c2_timeout - assert timeout",
            "rule": "failed",
        },
    }
    first_replay = json.loads(
        await replay_tool.handler(FailureReplayArgs(sample=sample, execute=False), context)
    )
    assert first_replay["allowed"] is True
    second_replay = json.loads(
        await replay_tool.handler(
            FailureReplayArgs(
                sample=sample,
                execute=False,
                remaining_budget={"tokens": 300, "turns": 1},
            ),
            context,
        )
    )
    assert second_replay["allowed"] is False
    assert second_replay["paused"] is True
    assert second_replay["minimal_sample"]["case"] == "tests/test_render.py::test_c2_timeout"
    assert second_replay["remaining_budget"] == {"tokens": 300, "turns": 1}
    third_replay = json.loads(
        await replay_tool.handler(
            FailureReplayArgs(sample=sample, execute=False, evidence=["new-log"]), context
        )
    )
    assert third_replay["allowed"] is True

    recorded = json.loads(
        await external_tool.handler(
            ExternalOpCheckArgs(
                action="record_issued",
                kind="publish",
                target="release-page",
                idempotent=False,
            ),
            context,
        )
    )
    assert recorded["ok"] is True
    operation_id = recorded["operation"]["operation_id"]
    uncertain = json.loads(
        await external_tool.handler(
            ExternalOpCheckArgs(action="check", operation_id=operation_id), context
        )
    )
    assert uncertain["action"] == "stop_replay_report_uncertainty"
    assert uncertain["uncertain"] is True
    not_applied = json.loads(
        await external_tool.handler(
            ExternalOpCheckArgs(
                action="check", operation_id=operation_id, observed_state="not_applied"
            ),
            context,
        )
    )
    assert not_applied["action"] == "no_auto_replay"
    assert not_applied["allowed_replay"] is False

    forked = json.loads(
        await fork_tool.handler(
            CheckpointForkArgs(
                checkpoint_id=checkpoint_id,
                acceptance=["C1", "C2"],
                paths=["path-a", "path-b"],
                compare=False,
            ),
            context,
        )
    )
    assert forked["ok"] is True
    assert forked["compared"] is False
    assert len(forked["paths"]) == 2
    assert len(forked["acceptance_fingerprint"]) == 64


async def test_fork_acceptance_runner_keeps_caller_sandbox_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认分叉验收器沿用调用方只读沙箱模式，并把工作区根切到被验收路径。"""
    from types import SimpleNamespace

    from xsgent.agent.permissions import SandboxMode
    from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
    from xsgent.agent.toolchain import fork as fork_module
    from xsgent.agent.toolchain.checkpoint import Checkpoint
    from xsgent.agent.toolchain.contract import Coverage, ExecutionState, Verdict
    from xsgent.agent.toolchain.fork import (
        ForkAcceptanceRequest,
        ForkPath,
        ToolchainForkAcceptanceRunner,
    )

    seen: list[ToolContext] = []

    async def fake_verify(request: Any, context: ToolContext) -> Any:
        del request
        seen.append(context)
        return SimpleNamespace(
            issues=(),
            execution=ExecutionState.COMPLETED,
            coverage=Coverage.COMPLETE,
            verdict=Verdict.CLEAN,
            inconsistent=False,
            checks=(),
            evidence_ref=None,
            snapshot="snap",
        )

    monkeypatch.setattr(fork_module, "run_verify", fake_verify)
    workspace = tmp_path / "path-a"
    workspace.mkdir()
    request = ForkAcceptanceRequest(
        checkpoint_id="cp-0001",
        checkpoint=Checkpoint(
            checkpoint_id="cp-0001",
            position="independent_verification_passed",
            created_at="2026-12-26T00:00:00Z",
            candidate_commit="abc123",
        ),
        path=ForkPath(path_id="path-1", label="path-a", workspace=str(workspace)),
        acceptance_items=["C1"],
        criteria={},
        acceptance_fingerprint="f" * 64,
        root=tmp_path,
    )
    readonly = ToolContext(
        root=tmp_path,
        confine=True,
        policy=SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path),
    )
    runner = ToolchainForkAcceptanceRunner(context=readonly, targets=["tests"])
    outcome = await runner(request)
    assert outcome.passed is True
    assert len(seen) == 1
    assert seen[0].root == workspace.resolve()
    assert seen[0].confine is True
    assert seen[0].policy is not None
    assert seen[0].policy.mode is SandboxMode.READ_ONLY
    assert seen[0].policy.workspace_root == workspace.resolve()
