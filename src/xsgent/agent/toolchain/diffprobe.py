"""差分测试（设计 0024 §5 表第 3 行）。

给定旧版与新版执行入口（可注入 handler 或 argv/command），对同一批输入（正常、异常、
重复执行）比较：

- stdout / stderr / 退出码；
- 副作用：每次执行前后对隔离工作目录做状态快照（默认文件树内容哈希，可注入状态读取器），
  给出新增/修改/删除的副作用差异；
- 重复执行（repeat >= 2）识别幂等性差异：例如两版输出一致，但新版第二次运行多添加一条路由。

报告逐条给出两版结果与差异类型，并明确标注：**旧版行为是参考，最终以已确认的需求为准**
（预期变化还是意外回归留给模型判断）。每次执行都在独立的临时工作目录中进行，不污染调用方工作区。
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import shutil
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from xsgent.agent.toolchain.runner import CheckRunner, ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.toolchain.worker import run_thread_settled
from xsgent.agent.tools import ToolContext, shell_argv

DIFF_WORK_RELATIVE_DIR = Path(".xsgent") / "localize" / "diff"
REFERENCE_NOTE = (
    "旧版行为是参考，最终以已确认的需求为准："
    "两版差异既可能是预期变化，也可能是意外回归，请结合需求判断并决定修复位置。"
)

ERR_DIFF_INVALID = "DIFF_INVALID"
ERR_DIFF_STATE_FAILED = "DIFF_STATE_READ_FAILED"


class DiffProbeError(Exception):
    """差分测试错误：带稳定错误码与恢复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        """导出结构化错误信息。"""
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


@dataclass(frozen=True)
class DiffInvocation:
    """一次差分执行请求（交给可注入 handler）。"""

    input_text: str
    workdir: Path
    input_path: Path
    run_index: int


DiffHandler = Callable[[DiffInvocation], RawExecution | Awaitable[RawExecution]]
StateReader = Callable[[Path], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class VersionSpec:
    """旧版或新版的执行入口：argv（含可选 ``{input}`` 占位符）或可注入 handler。"""

    label: str
    argv: list[str] | None = None
    handler: DiffHandler | None = None


class DifferentialCase(BaseModel):
    """一条差分测试输入。"""

    name: str = Field(description="用例名（如 normal / error / repeat）。")
    input: str = Field(default="", description="传给执行入口的输入文本。")
    repeat: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="可选：覆盖全局重复次数（>=2 用于识别幂等性差异）。",
    )
    kind: str = Field(default="normal", description="语义标签：normal / error / repeat 等。")


def snapshot_tree(root: Path) -> dict[str, str]:
    """默认状态读取器：对工作目录文件树计算相对路径 -> sha256 的内容快照。"""
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if ".git" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
        except OSError:
            continue
        result[rel] = digest.hexdigest()
    return result


class StateChange(BaseModel):
    """一次执行带来的状态变化（前后快照差异）。"""

    added: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)

    @property
    def empty(self) -> bool:
        """是否没有任何状态变化。"""
        return not (self.added or self.modified or self.removed)

    def summary(self) -> str:
        """简洁描述副作用变化。"""
        parts: list[str] = []
        if self.added:
            parts.append("新增 " + ", ".join(self.added))
        if self.modified:
            parts.append("修改 " + ", ".join(self.modified))
        if self.removed:
            parts.append("删除 " + ", ".join(self.removed))
        return "；".join(parts) if parts else "无状态变化"


def _change_between(before: Mapping[str, Any], after: Mapping[str, Any]) -> StateChange:
    added = sorted(key for key in after if key not in before)
    removed = sorted(key for key in before if key not in after)
    modified = sorted(key for key in before if key in after and before[key] != after[key])
    return StateChange(added=added, modified=modified, removed=removed)


def _state_value_diff(old_state: Mapping[str, Any], new_state: Mapping[str, Any]) -> str:
    """比较两版完整状态快照（路径集合与状态值），生成可读的差异说明。"""
    added = sorted(key for key in new_state if key not in old_state)
    removed = sorted(key for key in old_state if key not in new_state)
    modified = sorted(
        key for key in old_state if key in new_state and old_state[key] != new_state[key]
    )
    parts: list[str] = []
    if added:
        parts.append("新版新增 " + ", ".join(added))
    if modified:
        parts.append("同路径内容/状态不同 " + ", ".join(modified))
    if removed:
        parts.append("新版缺少 " + ", ".join(removed))
    return "；".join(parts) if parts else "路径集合与状态值均一致"


class DiffRun(BaseModel):
    """某个版本在一条输入上的一次执行记录。"""

    run_index: int
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None
    state_after: dict[str, Any] = Field(default_factory=dict)
    state_change: StateChange = Field(default_factory=StateChange)


class VersionRuns(BaseModel):
    """某个版本在一条输入上的全部执行记录。"""

    label: str
    runs: list[DiffRun] = Field(default_factory=list)
    final_state: dict[str, Any] = Field(default_factory=dict)
    idempotent: bool | None = Field(
        default=None,
        description="repeat>=2 时：后续运行的状态与输出是否与第一次一致；repeat=1 时为 null。",
    )


class Difference(BaseModel):
    """一条两版差异记录。"""

    kind: Literal["stdout", "stderr", "exit_code", "side_effect", "idempotency"]
    run_index: int | None = None
    old_value: Any = None
    new_value: Any = None
    summary: str = ""


class CaseComparison(BaseModel):
    """单条输入的两版比较结果。"""

    name: str
    input: str
    kind: str = "normal"
    repeat: int
    old: VersionRuns
    new: VersionRuns
    differences: list[Difference] = Field(default_factory=list)
    same: bool = True


class DifferentialReport(BaseModel):
    """差分测试报告：逐条输入两版结果、差异类型与参考声明。"""

    reference_note: str = REFERENCE_NOTE
    case_count: int = 0
    has_differences: bool = False
    difference_counts: dict[str, int] = Field(default_factory=dict)
    cases: list[CaseComparison] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class DifferentialRequest(BaseModel):
    """语义化差分测试请求（工具入口使用）。"""

    old_argv: list[str] | None = Field(
        default=None,
        description="旧版 argv（用 {input} 占位输入文件路径；无占位符时自动追加路径）。",
    )
    old_command: str | None = Field(
        default=None, description="旧版命令字符串；与 old_argv 二选一。"
    )
    new_argv: list[str] | None = Field(
        default=None,
        description="新版 argv（用 {input} 占位输入文件路径；无占位符时自动追加路径）。",
    )
    new_command: str | None = Field(
        default=None, description="新版命令字符串；与 new_argv 二选一。"
    )
    cases: list[str | dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "输入用例：字符串（自动命名 case-N，input 为字符串），或 "
            "{name, input, repeat, kind}；repeat>=2 用于识别幂等性差异。"
        ),
    )
    repeat: int = Field(default=1, ge=1, le=10, description="默认每条用例重复执行次数。")
    timeout_seconds: float = Field(default=60.0, gt=0, le=600.0, description="单次执行超时秒数。")

    @model_validator(mode="after")
    def _check_entries(self) -> DifferentialRequest:
        if not (self.old_argv or self.old_command):
            raise ValueError("必须提供 old_argv 或 old_command 之一")
        if not (self.new_argv or self.new_command):
            raise ValueError("必须提供 new_argv 或 new_command 之一")
        if not self.cases:
            raise ValueError("cases 不能为空")
        return self


class DifferentialTester:
    """在同一批输入上比较旧版与新版输出、退出码、副作用与幂等性。"""

    def __init__(
        self,
        root: Path,
        *,
        runner: CheckRunner | None = None,
        context: ToolContext | None = None,
        state_reader: StateReader | None = None,
        work_dir: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self.context = context
        self.state_reader: StateReader = state_reader or snapshot_tree
        self.work_dir = work_dir

    def _run_context(self, base: ToolContext | None, workdir: Path) -> ToolContext:
        if base is None:
            return ToolContext(root=workdir, confine=False)
        return ToolContext(
            root=workdir,
            confine=base.confine,
            policy=base.policy,
            provider=base.provider,
        )

    async def _read_state(self, workdir: Path) -> dict[str, Any]:
        try:
            raw = self.state_reader(workdir)
            if inspect.isawaitable(raw):
                raw = await raw
        except Exception as exc:
            raise DiffProbeError(
                ERR_DIFF_STATE_FAILED,
                f"读取执行状态快照失败：{exc}",
                next_action="检查可注入状态读取器或工作目录权限",
            ) from exc
        if not isinstance(raw, Mapping):
            raise DiffProbeError(
                ERR_DIFF_STATE_FAILED,
                "状态读取器必须返回映射（相对路径 -> 状态值）",
            )
        return {str(key): value for key, value in raw.items()}

    async def _invoke(
        self,
        spec: VersionSpec,
        case_name: str,
        invocation: DiffInvocation,
        timeout_seconds: float,
    ) -> RawExecution:
        if spec.handler is not None:
            try:
                raw = spec.handler(invocation)
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception as exc:
                return RawExecution(cwd=str(invocation.workdir), error=f"执行入口异常：{exc}")
            if not isinstance(raw, RawExecution):
                return RawExecution(
                    cwd=str(invocation.workdir),
                    error="执行入口必须返回 RawExecution",
                )
            return raw
        if not spec.argv:
            raise DiffProbeError(ERR_DIFF_INVALID, f"版本 {spec.label} 缺少 argv 或 handler")
        replaced = False
        argv: list[str] = []
        for token in spec.argv:
            if "{input}" in token:
                replaced = True
                argv.append(token.replace("{input}", str(invocation.input_path)))
            else:
                argv.append(token)
        if not replaced:
            argv.append(str(invocation.input_path))
        exec_spec = ExecSpec(
            name=f"diff-{case_name}-{spec.label}",
            source="differential",
            argv=argv,
            timeout_seconds=timeout_seconds,
        )
        return await self.runner.run(exec_spec, self._run_context(self.context, invocation.workdir))

    async def _run_version(
        self,
        spec: VersionSpec,
        case: DifferentialCase,
        repeat: int,
        timeout_seconds: float,
        parent: Path,
    ) -> VersionRuns:
        session = parent / f"{spec.label}-{uuid.uuid4().hex[:8]}"
        workdir = session / "work"
        input_path = session / "input.txt"

        def _prep_case() -> None:
            workdir.mkdir(parents=True, exist_ok=True)
            input_path.write_text(case.input, encoding="utf-8")

        try:
            await run_thread_settled(_prep_case)
            previous_state = await self._read_state(workdir)
            runs: list[DiffRun] = []
            for run_index in range(1, repeat + 1):
                invocation = DiffInvocation(
                    input_text=case.input,
                    workdir=workdir,
                    input_path=input_path,
                    run_index=run_index,
                )
                raw = await self._invoke(spec, case.name, invocation, timeout_seconds)
                state = await self._read_state(workdir)
                change = _change_between(previous_state, state)
                runs.append(
                    DiffRun(
                        run_index=run_index,
                        exit_code=raw.exit_code,
                        stdout=raw.stdout,
                        stderr=raw.stderr,
                        timed_out=raw.timed_out,
                        error=raw.error,
                        state_after=dict(state),
                        state_change=change,
                    )
                )
                previous_state = state
            idempotent: bool | None = None
            if repeat >= 2:
                first = runs[0]
                idempotent = all(
                    run.state_after == first.state_after
                    and run.stdout == first.stdout
                    and run.stderr == first.stderr
                    and run.exit_code == first.exit_code
                    and run.timed_out == first.timed_out
                    for run in runs[1:]
                )
            return VersionRuns(
                label=spec.label,
                runs=runs,
                final_state=dict(previous_state),
                idempotent=idempotent,
            )
        finally:
            with contextlib.suppress(OSError):
                await run_thread_settled(shutil.rmtree, session, True)

    def _compare_case(
        self,
        case: DifferentialCase,
        repeat: int,
        old: VersionRuns,
        new: VersionRuns,
    ) -> CaseComparison:
        differences: list[Difference] = []
        for old_run, new_run in zip(old.runs, new.runs, strict=True):
            index = old_run.run_index
            if old_run.exit_code != new_run.exit_code:
                differences.append(
                    Difference(
                        kind="exit_code",
                        run_index=index,
                        old_value=old_run.exit_code,
                        new_value=new_run.exit_code,
                        summary=(f"退出码不同：旧版 {old_run.exit_code}，新版 {new_run.exit_code}"),
                    )
                )
            if old_run.stdout != new_run.stdout:
                differences.append(
                    Difference(
                        kind="stdout",
                        run_index=index,
                        old_value=old_run.stdout,
                        new_value=new_run.stdout,
                        summary="标准输出不同",
                    )
                )
            if old_run.stderr != new_run.stderr:
                differences.append(
                    Difference(
                        kind="stderr",
                        run_index=index,
                        old_value=old_run.stderr,
                        new_value=new_run.stderr,
                        summary="标准错误不同",
                    )
                )
            old_change = old_run.state_change.model_dump(mode="json")
            new_change = new_run.state_change.model_dump(mode="json")
            # 副作用必须同时比较路径集合与路径对应状态值：同一路径写入不同内容也是差异
            old_state = old_run.state_after
            new_state = new_run.state_after
            if old_change != new_change or old_state != new_state:
                content_diff = _state_value_diff(old_state, new_state)
                differences.append(
                    Difference(
                        kind="side_effect",
                        run_index=index,
                        old_value=old_state,
                        new_value=new_state,
                        summary=(
                            f"第 {index} 次执行副作用不同："
                            f"旧版（{old_run.state_change.summary()}），"
                            f"新版（{new_run.state_change.summary()}）；"
                            f"状态快照差异：{content_diff}"
                        ),
                    )
                )
            if (old_run.timed_out or old_run.error) != (new_run.timed_out or new_run.error):
                differences.append(
                    Difference(
                        kind="exit_code",
                        run_index=index,
                        old_value=old_run.error or ("timeout" if old_run.timed_out else ""),
                        new_value=new_run.error or ("timeout" if new_run.timed_out else ""),
                        summary="执行失败/超时状态不同（属于执行状态差异，不是退出码差异）",
                    )
                )
        if (
            old.idempotent is not None
            and new.idempotent is not None
            and old.idempotent != new.idempotent
        ):
            differences.append(
                Difference(
                    kind="idempotency",
                    run_index=None,
                    old_value=old.idempotent,
                    new_value=new.idempotent,
                    summary=(
                        f"幂等性不同：旧版 {'幂等' if old.idempotent else '非幂等'}，"
                        f"新版 {'幂等' if new.idempotent else '非幂等'}"
                    ),
                )
            )
        return CaseComparison(
            name=case.name,
            input=case.input,
            kind=case.kind,
            repeat=repeat,
            old=old,
            new=new,
            differences=differences,
            same=not differences,
        )

    async def compare(
        self,
        old: VersionSpec,
        new: VersionSpec,
        cases: Sequence[DifferentialCase],
        *,
        repeat: int = 1,
        timeout_seconds: float = 60.0,
    ) -> DifferentialReport:
        """对每条输入分别运行旧版与新版并比较结果。"""
        if not cases:
            raise DiffProbeError(ERR_DIFF_INVALID, "cases 不能为空")
        for spec in (old, new):
            if spec.handler is None and not spec.argv:
                raise DiffProbeError(
                    ERR_DIFF_INVALID, f"版本 {spec.label} 必须提供 argv 或 handler"
                )
        parent = (
            self.work_dir or (self.root / DIFF_WORK_RELATIVE_DIR)
        ) / f"run-{uuid.uuid4().hex[:8]}"
        comparisons: list[CaseComparison] = []
        try:
            await run_thread_settled(parent.mkdir, parents=True, exist_ok=True)
            for case in cases:
                case_repeat = case.repeat if case.repeat is not None else repeat
                if case_repeat < 1:
                    raise DiffProbeError(ERR_DIFF_INVALID, "repeat 必须 >= 1")
                old_runs = await self._run_version(old, case, case_repeat, timeout_seconds, parent)
                new_runs = await self._run_version(new, case, case_repeat, timeout_seconds, parent)
                comparisons.append(self._compare_case(case, case_repeat, old_runs, new_runs))
        finally:
            with contextlib.suppress(OSError):
                await run_thread_settled(shutil.rmtree, parent, ignore_errors=True)

        counts: dict[str, int] = {}
        for comparison in comparisons:
            for difference in comparison.differences:
                counts[difference.kind] = counts.get(difference.kind, 0) + 1
        notes = [REFERENCE_NOTE]
        if any(c.repeat < 2 for c in comparisons):
            notes.append("部分用例只执行了一次（repeat=1），未判定幂等性差异；可用 repeat>=2 复查")
        return DifferentialReport(
            reference_note=REFERENCE_NOTE,
            case_count=len(comparisons),
            has_differences=any(not item.same for item in comparisons),
            difference_counts=counts,
            cases=comparisons,
            notes=notes,
        )


def build_case(raw: str | dict[str, Any], index: int) -> DifferentialCase:
    """把字符串或字典输入规范化为 :class:`DifferentialCase`。"""
    if isinstance(raw, str):
        return DifferentialCase(name=f"case-{index}", input=raw)
    data = dict(raw)
    if not data.get("name"):
        data["name"] = f"case-{index}"
    if "input" not in data:
        data["input"] = ""
    return DifferentialCase.model_validate(data)


def spec_from_argv_or_command(
    label: str,
    argv: list[str] | None,
    command: str | None,
) -> VersionSpec:
    """由工具参数构造版本执行入口。"""
    if argv:
        return VersionSpec(label=label, argv=list(argv))
    if command and command.strip():
        return VersionSpec(label=label, argv=shell_argv(command))
    raise DiffProbeError(
        ERR_DIFF_INVALID,
        f"版本 {label} 必须提供 argv 或 command",
        next_action=f"提供 {label}_argv 或 {label}_command",
    )
