"""工具链阶段 4「按数据扩展」第一部分测试：Git Bisect、Delta Debugging 与差分测试。

全部在 ``tmp_path`` 临时目录/临时 git 仓库里完成：二分用确定性临时提交历史覆盖 skip，
ddmin 用确定性谓词与本地 Python 脚本覆盖失败特征比对，差分测试用本地小脚本与可注入
handler/状态读取器覆盖输出、退出码、副作用与幂等性差异；不依赖网络或真实等待。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from xsgent.agent.toolchain.bisect import (
    BisectError,
    BisectLocator,
    BisectRequest,
)
from xsgent.agent.toolchain.ddmin import (
    DeltaDebugger,
    FailureSignaturePredicate,
)
from xsgent.agent.toolchain.diffprobe import (
    REFERENCE_NOTE,
    DifferentialCase,
    DifferentialTester,
    VersionSpec,
)
from xsgent.agent.toolchain.localize_tools import (
    DeltaDebugArgs,
    DifferentialTestArgs,
    GitBisectLocateArgs,
    register_localize_tools,
)
from xsgent.agent.toolchain.replay import build_signature
from xsgent.agent.toolchain.runner import RawExecution
from xsgent.agent.tools import ToolContext, ToolRegistry, build_default_registry


def _git(repo: Path, *args: str) -> str:
    """在临时仓库执行 git 命令并返回标准输出。"""
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return proc.stdout


def _init_repo(tmp_path: Path) -> Path:
    """构造空的临时 git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@localhost")
    return repo


def _write_commit(repo: Path, files: dict[str, str], message: str) -> str:
    """写入文件并提交，返回提交哈希。"""
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


_CHECK_SCRIPT = """import pathlib
import sys

app = pathlib.Path("app.py").read_text(encoding="utf-8")
if "BUILD_BROKEN" in app:
    print("BUILD_FAILED: cannot build")
    sys.exit(125)
if "BUG" in app:
    print("ERROR: regression failing")
    sys.exit(1)
print("OK")
"""


def _make_bisect_repo(tmp_path: Path) -> dict[str, Any]:
    """构造含 good / 构建失败 skip / regression 提交的确定性线性历史。"""
    repo = _init_repo(tmp_path)
    good = _write_commit(repo, {"app.py": "VALUE = 1\n", "check.py": _CHECK_SCRIPT}, "good")
    good2 = _write_commit(repo, {"app.py": "VALUE = 2\n"}, "good2")
    skip = _write_commit(repo, {"app.py": "BUILD_BROKEN\n"}, "broken build")
    culprit = _write_commit(repo, {"app.py": "BUG = True\n"}, "introduce regression")
    bad = _write_commit(repo, {"app.py": "BUG = True\nMORE = 1\n"}, "more bad")
    return {
        "repo": repo,
        "good": good,
        "good2": good2,
        "skip": skip,
        "culprit": culprit,
        "bad": bad,
    }


async def test_git_bisect_finds_culprit_and_skips_unbuildable_commit(tmp_path: Path) -> None:
    """二分定位回归：无法构建的提交（退出码 125）标为 skip，不误判为 bad，且不污染工作区。"""
    data = _make_bisect_repo(tmp_path)
    repo: Path = data["repo"]
    head_before = _git(repo, "rev-parse", "HEAD").strip()
    status_before = _git(repo, "status", "--porcelain")

    locator = BisectLocator(repo)
    report = await locator.locate(
        BisectRequest(
            good=data["good"],
            bad=data["bad"],
            argv=[sys.executable, "check.py"],
            timeout_seconds=10.0,
            max_steps=12,
        )
    )

    assert report.status == "found"
    assert report.candidate_commit == data["culprit"]
    assert report.good == data["good"]
    assert report.bad == data["bad"]
    assert data["skip"] in report.skipped_commits
    skip_steps = [
        step for step in report.steps if step.commit == data["skip"] and step.verdict == "skip"
    ]
    assert skip_steps and "125" in skip_steps[0].reason
    assert any(step.commit == data["culprit"] and step.verdict == "bad" for step in report.steps)
    assert report.budget["used_steps"] == len(report.steps)
    assert report.budget["remaining_steps"] == 12 - len(report.steps)
    assert "跳过" in report.note

    # 隔离：原仓库 HEAD 与工作区未变化，临时 worktree 已回收
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before
    assert _git(repo, "status", "--porcelain") == status_before
    worktree_root = repo / ".xsgent" / "localize" / "worktrees"
    assert not worktree_root.exists() or not any(worktree_root.iterdir())


async def test_git_bisect_treats_build_failure_pattern_as_skip(tmp_path: Path) -> None:
    """即使退出码不在 skip 列表，输出命中构建失败特征也标为 skip 而不判 bad。"""
    data = _make_bisect_repo(tmp_path)
    repo: Path = data["repo"]
    locator = BisectLocator(repo)
    report = await locator.locate(
        BisectRequest(
            good=data["good"],
            bad=data["bad"],
            argv=[sys.executable, "check.py"],
            timeout_seconds=10.0,
            skip_exit_codes=[],
            skip_patterns=["BUILD_FAILED"],
            max_steps=12,
        )
    )
    assert report.status == "found"
    assert report.candidate_commit == data["culprit"]
    assert data["skip"] in report.skipped_commits
    assert any(
        step.commit == data["skip"] and step.verdict == "skip" and "构建失败特征" in step.reason
        for step in report.steps
    )


async def test_git_bisect_reports_invalid_endpoint_when_bad_not_reproduced(tmp_path: Path) -> None:
    """bad 端点未复现故障时明确返回 invalid_endpoint，不给误导性候选提交。"""
    data = _make_bisect_repo(tmp_path)
    repo: Path = data["repo"]
    locator = BisectLocator(repo)
    report = await locator.locate(
        BisectRequest(
            good=data["good"],
            bad=data["good2"],
            argv=[sys.executable, "check.py"],
            timeout_seconds=10.0,
        )
    )
    assert report.status == "invalid_endpoint"
    assert report.candidate_commit is None
    assert len(report.steps) == 1
    assert report.steps[0].phase == "verify_bad"
    assert report.steps[0].verdict == "good"


async def test_git_bisect_rejects_invalid_requests(tmp_path: Path) -> None:
    """缺少复现脚本或 good 不是 bad 祖先时返回结构化错误码。"""
    data = _make_bisect_repo(tmp_path)
    repo: Path = data["repo"]
    locator = BisectLocator(repo)
    with pytest.raises(BisectError) as missing:
        await locator.locate(BisectRequest(good=data["good"], bad=data["bad"]))
    assert missing.value.code == "BISECT_INVALID"

    with pytest.raises(BisectError) as not_ancestor:
        await locator.locate(
            BisectRequest(
                good=data["bad"],
                bad=data["good"],
                argv=[sys.executable, "check.py"],
            )
        )
    assert not_ancestor.value.code == "BISECT_NOT_ANCESTOR"


# ---------------------------------------------------------------------------
# Delta Debugging
# ---------------------------------------------------------------------------


async def test_delta_debug_reduces_to_one_minimal_case(tmp_path: Path) -> None:
    """确定性谓词（同时包含 X 与 Y 即失败）：ddmin 缩减到 1-minimal 并记录缩掉部分与预算。"""

    def predicate(candidate: list[Any]) -> bool:
        return "X" in candidate and "Y" in candidate

    items = ["noise-1", "X", "noise-2", "Y", "noise-3", "noise-4"]
    debugger = DeltaDebugger(max_steps=100)
    result = await debugger.reduce(items, predicate)

    assert result.status == "minimal"
    assert result.minimal == ["X", "Y"]
    assert sorted(result.removed) == sorted(["noise-1", "noise-2", "noise-3", "noise-4"])
    assert result.reductions
    assert result.steps == result.budget["used_steps"] >= 1
    assert result.budget["remaining_steps"] == 100 - result.steps
    assert result.budget["max_steps"] == 100
    assert "1-minimal" in result.note


async def test_delta_debug_never_treats_inconclusive_as_reduced(tmp_path: Path) -> None:
    """谓词报错/不确定时不接受缩减，也不会把不确定误判为已缩减。"""

    def uncertain(candidate: list[Any]) -> bool:
        if "A" not in candidate:
            raise RuntimeError("predicate uncertain")
        return "X" in candidate and "Y" in candidate

    debugger = DeltaDebugger(max_steps=100)
    result = await debugger.reduce(["A", "X", "B", "Y", "C"], uncertain)

    assert result.status == "minimal"
    assert result.minimal is not None
    assert "A" in result.minimal
    assert result.minimal == ["A", "X", "Y"]
    assert result.inconclusive_checks >= 1
    assert "尚未被证伪" in result.note
    assert "不能断言严格 1-minimal" in result.note

    def always_raises(candidate: list[Any]) -> bool:
        raise RuntimeError(f"boom: {candidate}")

    failed_initial = await debugger.reduce(["a", "b", "c"], always_raises)
    assert failed_initial.status == "inconclusive"
    assert failed_initial.minimal is None
    assert failed_initial.removed == []
    assert failed_initial.inconclusive_checks == 1


async def test_delta_debug_reports_budget_exhaustion_without_overclaiming(tmp_path: Path) -> None:
    """预算耗尽时返回 budget_exhausted 与当前部分结果，不声称已证明 1-minimal。"""

    def predicate(candidate: list[Any]) -> bool:
        return "X" in candidate and "Y" in candidate

    debugger = DeltaDebugger(max_steps=1)
    result = await debugger.reduce(["a", "X", "b", "Y"], predicate)
    assert result.status == "budget_exhausted"
    assert result.minimal is not None
    assert result.budget["used_steps"] == 1
    assert result.budget["remaining_steps"] == 0
    assert "未证明" in result.note or "尚未证明" in result.note


async def test_delta_debug_failure_signature_predicate_matches_replay_signature(
    tmp_path: Path,
) -> None:
    """默认谓词可用阶段 3 失败特征比对：脚本在同时包含 X 与 Y 时输出同一错误行。"""
    script = tmp_path / "check.py"
    script.write_text(
        "import pathlib\n"
        "import sys\n"
        "text = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "if 'X' in text and 'Y' in text:\n"
        "    print('ERROR: boom')\n"
        "    sys.exit(1)\n"
        "print('ok')\n",
        encoding="utf-8",
    )
    expected = build_signature("dd-case", exit_code=1, output="ERROR: boom")
    predicate = FailureSignaturePredicate(
        [sys.executable, str(script), "{input}"],
        expected,
        root=tmp_path,
        timeout_seconds=10.0,
    )
    result = await DeltaDebugger(max_steps=100).reduce(
        ["noise", "X", "more", "Y", "tail"], predicate
    )
    assert result.status == "minimal"
    assert result.minimal == ["X", "Y"]
    assert result.steps == result.budget["used_steps"]
    # 临时输入文件已清理
    input_dir = tmp_path / ".xsgent" / "localize" / "inputs"
    assert not input_dir.exists() or not any(input_dir.iterdir())


# ---------------------------------------------------------------------------
# 差分测试
# ---------------------------------------------------------------------------


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


_OLD_IDEMPOTENT_SCRIPT = """import pathlib
import sys

text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
print("out:" + text)
pathlib.Path("state.txt").write_text("route-a\\n", encoding="utf-8")
"""

_NEW_APPENDS_SCRIPT = """import pathlib
import sys

text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
print("out:" + text)
with pathlib.Path("state.txt").open("a", encoding="utf-8") as handle:
    handle.write("route-a\\n")
"""


async def test_differential_detects_side_effect_and_idempotency_difference(
    tmp_path: Path,
) -> None:
    """两版输出与退出码一致，但新版第二次运行多添加一条路由：报告副作用与幂等性差异。"""
    old_script = _write_script(tmp_path, "old_app.py", _OLD_IDEMPOTENT_SCRIPT)
    new_script = _write_script(tmp_path, "new_app.py", _NEW_APPENDS_SCRIPT)
    tester = DifferentialTester(tmp_path)
    report = await tester.compare(
        VersionSpec(label="old", argv=[sys.executable, str(old_script), "{input}"]),
        VersionSpec(label="new", argv=[sys.executable, str(new_script), "{input}"]),
        [DifferentialCase(name="repeat", input="hello", repeat=2, kind="repeat")],
        repeat=2,
        timeout_seconds=10.0,
    )

    assert report.has_differences is True
    assert report.reference_note == REFERENCE_NOTE
    assert "旧版行为是参考，最终以已确认的需求为准" in report.reference_note
    case = report.cases[0]
    assert case.same is False
    kinds = {item.kind for item in case.differences}
    assert "side_effect" in kinds
    assert "idempotency" in kinds
    assert "stdout" not in kinds
    assert "exit_code" not in kinds
    assert case.old.idempotent is True
    assert case.new.idempotent is False
    assert case.old.runs[0].stdout == case.new.runs[0].stdout == "out:hello\n"
    assert case.old.runs[1].state_change.empty is True
    assert case.new.runs[1].state_change.modified == ["state.txt"]
    assert report.difference_counts["side_effect"] == 1
    assert report.difference_counts["idempotency"] == 1


_OLD_ROUTE_A_SCRIPT = """import pathlib
import sys

text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
print("out:" + text)
pathlib.Path("state.txt").write_text("route-a\\n", encoding="utf-8")
"""

_NEW_ROUTE_B_SCRIPT = """import pathlib
import sys

text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
print("out:" + text)
pathlib.Path("state.txt").write_text("route-b\\n", encoding="utf-8")
"""


async def test_differential_detects_same_path_different_content_side_effect(
    tmp_path: Path,
) -> None:
    """两版输出、退出码与改动路径集合相同，但同一路径写入不同内容也必须报副作用差异。"""
    old_script = _write_script(tmp_path, "old_route.py", _OLD_ROUTE_A_SCRIPT)
    new_script = _write_script(tmp_path, "new_route.py", _NEW_ROUTE_B_SCRIPT)
    tester = DifferentialTester(tmp_path)
    report = await tester.compare(
        VersionSpec(label="old", argv=[sys.executable, str(old_script), "{input}"]),
        VersionSpec(label="new", argv=[sys.executable, str(new_script), "{input}"]),
        [DifferentialCase(name="normal", input="hello", kind="normal")],
        repeat=1,
        timeout_seconds=10.0,
    )

    assert report.has_differences is True
    assert report.difference_counts.get("side_effect", 0) >= 1
    case = report.cases[0]
    assert case.same is False
    side_effects = [item for item in case.differences if item.kind == "side_effect"]
    assert len(side_effects) == 1
    item = side_effects[0]
    assert item.old_value["state.txt"] != item.new_value["state.txt"]
    assert "同路径内容/状态不同 state.txt" in item.summary
    assert "stdout" not in {diff.kind for diff in case.differences}
    assert "exit_code" not in {diff.kind for diff in case.differences}


async def test_differential_identical_versions_have_no_differences(tmp_path: Path) -> None:
    """两版脚本与行为完全一致时报告无差异且两版都幂等。"""
    script = _write_script(tmp_path, "same_app.py", _OLD_IDEMPOTENT_SCRIPT)
    tester = DifferentialTester(tmp_path)
    report = await tester.compare(
        VersionSpec(label="old", argv=[sys.executable, str(script)]),
        VersionSpec(label="new", argv=[sys.executable, str(script)]),
        [DifferentialCase(name="normal", input="abc", repeat=2)],
        repeat=2,
        timeout_seconds=10.0,
    )
    assert report.has_differences is False
    assert report.difference_counts == {}
    case = report.cases[0]
    assert case.same is True
    assert case.old.idempotent is True
    assert case.new.idempotent is True
    # 未提供 {input} 占位符时自动追加输入文件路径
    assert case.old.runs[0].stdout == "out:abc\n"


async def test_differential_injected_handlers_compare_output_code_and_side_effects(
    tmp_path: Path,
) -> None:
    """注入 handler 与状态读取器：覆盖正常/异常输入的 stdout、stderr、退出码与副作用差异。"""

    def old_handler(invocation: Any) -> RawExecution:
        return RawExecution(exit_code=0, stdout="ok\n", stderr="")

    async def new_handler(invocation: Any) -> RawExecution:
        (invocation.workdir / "marker.txt").write_text(invocation.input_text, encoding="utf-8")
        if invocation.input_text == "bad":
            return RawExecution(exit_code=2, stdout="FAIL\n", stderr="err line\n")
        return RawExecution(exit_code=0, stdout="ok\n", stderr="")

    def state_reader(workdir: Path) -> dict[str, Any]:
        marker = workdir / "marker.txt"
        return {"marker": marker.read_text(encoding="utf-8") if marker.exists() else ""}

    tester = DifferentialTester(tmp_path, state_reader=state_reader)
    report = await tester.compare(
        VersionSpec(label="old", handler=old_handler),
        VersionSpec(label="new", handler=new_handler),
        [
            DifferentialCase(name="normal", input="good", kind="normal"),
            DifferentialCase(name="error", input="bad", kind="error"),
        ],
        repeat=1,
        timeout_seconds=10.0,
    )

    by_name = {case.name: case for case in report.cases}
    normal = by_name["normal"]
    assert {item.kind for item in normal.differences} == {"side_effect"}
    assert normal.old.runs[0].state_after == {"marker": ""}
    assert normal.new.runs[0].state_after == {"marker": "good"}

    error = by_name["error"]
    assert {item.kind for item in error.differences} == {
        "exit_code",
        "stdout",
        "stderr",
        "side_effect",
    }
    assert error.old.idempotent is None
    assert error.new.idempotent is None
    assert "repeat>=2" in " ".join(report.notes)


# ---------------------------------------------------------------------------
# 工具注册与串联
# ---------------------------------------------------------------------------


def test_register_localize_tools_and_default_registry(tmp_path: Path) -> None:
    """三个定位工具注册到独立注册表与默认注册表，参数模型只表达语义。"""
    registry = ToolRegistry(root=tmp_path)
    register_localize_tools(registry)
    assert [tool.name for tool in registry.list_tools()] == [
        "git_bisect_locate",
        "delta_debug",
        "differential_test",
    ]
    default = build_default_registry(tmp_path)
    for name in ("git_bisect_locate", "delta_debug", "differential_test"):
        assert default.get(name) is not None

    with pytest.raises(ValidationError):
        GitBisectLocateArgs.model_validate({})
    with pytest.raises(ValidationError):
        DeltaDebugArgs.model_validate({"items": ["x"], "predicate": "unknown"})
    with pytest.raises(ValidationError):
        DifferentialTestArgs.model_validate({"old_command": "echo old", "cases": ["x"]})
    with pytest.raises(ValidationError):
        DifferentialTestArgs.model_validate(
            {"old_command": "echo old", "new_command": "echo new", "cases": []}
        )


async def test_localize_tools_handlers_return_structured_results(tmp_path: Path) -> None:
    """工具处理器串联：delta_debug 缩减与 differential_test 报告均返回 ok=True JSON。"""
    registry = ToolRegistry(root=tmp_path)
    register_localize_tools(registry)
    context = ToolContext(root=tmp_path, confine=False)

    delta_tool = registry.get("delta_debug")
    assert delta_tool is not None
    delta_raw = await delta_tool.handler(
        DeltaDebugArgs(
            items=["noise", "X", "more", "Y"],
            predicate="contains_all",
            pattern_items=["X", "Y"],
        ),
        context,
    )
    delta_payload = json.loads(delta_raw)
    assert delta_payload["ok"] is True
    assert delta_payload["status"] == "minimal"
    assert delta_payload["minimal"] == ["X", "Y"]

    old_script = _write_script(tmp_path, "old_small.py", _OLD_IDEMPOTENT_SCRIPT)
    new_script = _write_script(tmp_path, "new_small.py", _NEW_APPENDS_SCRIPT)
    diff_tool = registry.get("differential_test")
    assert diff_tool is not None
    diff_raw = await diff_tool.handler(
        DifferentialTestArgs(
            old_argv=[sys.executable, str(old_script), "{input}"],
            new_argv=[sys.executable, str(new_script), "{input}"],
            cases=[{"name": "repeat", "input": "hi", "repeat": 2}],
            repeat=2,
            timeout_seconds=10.0,
        ),
        context,
    )
    diff_payload = json.loads(diff_raw)
    assert diff_payload["ok"] is True
    assert diff_payload["has_differences"] is True
    assert "旧版行为是参考，最终以已确认的需求为准" in diff_payload["reference_note"]
