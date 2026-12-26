"""阶段 4「按数据扩展」第一部分定位类工具的语义化入口。

- ``git_bisect_locate``：在隔离 worktree 中二分定位引入故障的候选提交；
- ``delta_debug``：在保持同一失败特征的前提下用 ddmin 缩减输入到 1-minimal；
- ``differential_test``：对同一批输入比较新旧版的 stdout/stderr/退出码/副作用与幂等性。

全部工具只表达语义，失败以结构化 JSON（``ok=False`` + 错误码/建议）返回，不抛异常击穿
模型循环；不会把无法构建/超时/不确定误判为 bad 或“已缩减”。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from xsgent.agent.toolchain.bisect import BisectError, BisectLocator, BisectRequest
from xsgent.agent.toolchain.ddmin import (
    DeltaDebugError,
    DeltaDebugger,
    FailureSignaturePredicate,
)
from xsgent.agent.toolchain.diffprobe import (
    DifferentialRequest,
    DifferentialTester,
    DiffProbeError,
    build_case,
    spec_from_argv_or_command,
)
from xsgent.agent.toolchain.replay import FailureSignature
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, shell_argv


def _dump(payload: dict[str, Any]) -> str:
    """把结构化结果序列化为模型可读的 JSON 文本。"""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(exc: BisectError | DeltaDebugError | DiffProbeError) -> str:
    return _dump(exc.to_dict())


class GitBisectLocateArgs(BaseModel):
    """``git_bisect_locate`` 参数：good/bad 提交与稳定复现脚本。"""

    good: str = Field(description="已知正常的提交/引用（如 v1.2.0 或提交哈希）。")
    bad: str = Field(default="HEAD", description="已知出错的提交/引用（默认 HEAD）。")
    argv: list[str] | None = Field(
        default=None,
        description="稳定复现脚本 argv 数组（不经 shell）；与 command 二选一。",
    )
    command: str | None = Field(
        default=None,
        description="稳定复现脚本命令字符串（经平台 shell 包装）；与 argv 二选一。",
    )
    timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        le=600.0,
        description="单次复现运行超时秒数；超时按不确定 skip 处理，不判 bad。",
    )
    max_steps: int = Field(
        default=64,
        ge=1,
        le=1000,
        description="最多执行多少次复现探测（含端点校验）；耗尽返回预算不足。",
    )
    skip_exit_codes: list[int] = Field(
        default_factory=lambda: [125],
        description="判为无法构建/跳过的退出码（git bisect 约定 125）。",
    )
    skip_patterns: list[str] = Field(
        default_factory=lambda: [
            "BUILD_FAILED",
            "build failed",
            "build error",
            "cannot build",
            "compile error",
        ],
        description="输出命中即标为 skip 的构建失败特征子串（大小写不敏感）。",
    )
    validate_endpoints: bool = Field(
        default=True,
        description="为 true 时先确认 bad 确实失败、good 确实通过，避免错误端点误导二分。",
    )


class DeltaDebugArgs(BaseModel):
    """``delta_debug`` 参数：候选输入集合与失败谓词描述。"""

    items: list[Any] = Field(
        description="候选输入元素列表（字符串/行/JSON 元素）；缩减后仍保持同一失败特征。",
    )
    predicate: Literal["contains_all", "contains_any", "failure_signature"] = Field(
        default="contains_all",
        description=(
            "失败谓词：contains_all=同时包含 pattern_items 全部元素即失败；"
            "contains_any=包含任一元素即失败；failure_signature=运行命令比较失败特征。"
        ),
    )
    pattern_items: list[Any] = Field(
        default_factory=list,
        description="contains_all/contains_any 的模式元素列表（非空）。",
    )
    argv: list[str] | None = Field(
        default=None,
        description=(
            "failure_signature 模式下的命令 argv（不经 shell）；"
            "可用 {input} 占位输入文件路径，无占位符时自动追加路径。"
        ),
    )
    command: str | None = Field(
        default=None,
        description="failure_signature 模式下的命令字符串（经平台 shell 包装）；与 argv 二选一。",
    )
    expected_signature: dict[str, Any] | None = Field(
        default=None,
        description=(
            "failure_signature 模式下的目标失败特征：{case, exit_code?, error_line?, rule?}，"
            "与阶段 3 replay 的 FailureSignature 一致。"
        ),
    )
    input_placeholder: str = Field(
        default="{input}", description="failure_signature 模式下 argv 的输入路径占位符。"
    )
    timeout_seconds: float = Field(
        default=60.0, gt=0, le=600.0, description="failure_signature 模式下单次运行超时秒数。"
    )
    max_steps: int = Field(
        default=200, ge=1, le=2000, description="最多执行多少次谓词判定；耗尽返回部分缩减结果。"
    )


class DifferentialTestArgs(DifferentialRequest):
    """``differential_test`` 参数：新旧版执行入口与同一批输入。"""


_GIT_BISECT_LOCATE_DESCRIPTION = (
    "Git Bisect 定位回归：给定仓库中的 good/bad 提交与稳定复现脚本（argv 或 command），"
    "在隔离临时 worktree 中经公共执行层二分提交历史。复现脚本返回 0 判 good、非零判 bad；"
    "返回 125（git bisect 跳过约定）或输出命中构建失败特征、或超时都标为 skip，"
    "绝不误判为 bad。默认先校验端点（bad 确实失败、good 确实通过）。"
    "返回引入故障的候选提交、每步提交与判定结果、被跳过的提交及剩余预算，"
    "供模型解释候选提交与故障的因果关系。不污染当前工作区，临时 worktree 自动回收。"
)

_DELTA_DEBUG_DESCRIPTION = (
    "Delta Debugging 缩减输入：经典 ddmin 算法在保持同一失败特征的前提下，"
    "把候选输入列表/行缩减到 1-minimal 最小案例。谓词可选 contains_all / contains_any / "
    "failure_signature（运行命令并比较阶段 3 FailureSignature：用例名+退出码+关键错误行/规则）。"
    "谓词报错、返回不确定、超时或被拒时绝不会误判为已缩减。"
    "返回最小案例、被缩掉的元素、缩减步骤、调用步数与剩余预算。"
)

_DIFFERENTIAL_TEST_DESCRIPTION = (
    "差分测试：给定旧版与新版执行入口（argv/command，或程序内注入 handler），"
    "对同一批输入（正常/异常/重复执行）在各自隔离工作目录中运行，比较 stdout、stderr、"
    "退出码与副作用（执行前后状态快照差异），并用 repeat>=2 识别幂等性差异"
    "（例如两版输出一致但新版第二次运行多添加一条路由）。"
    "报告逐条给出两版结果与差异类型，并明确声明：旧版行为是参考，最终以已确认的需求为准；"
    "预期变化与意外回归的判定留给模型。"
)


async def _git_bisect_locate_handler(args: GitBisectLocateArgs, context: ToolContext) -> str:
    request = BisectRequest(
        good=args.good,
        bad=args.bad,
        argv=args.argv,
        command=args.command,
        timeout_seconds=args.timeout_seconds,
        max_steps=args.max_steps,
        skip_exit_codes=list(args.skip_exit_codes),
        skip_patterns=list(args.skip_patterns),
        validate_endpoints=args.validate_endpoints,
    )
    locator = BisectLocator(Path(context.root))
    try:
        report = await locator.locate(request, context=context)
    except BisectError as exc:
        return _error(exc)
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


def _pattern_predicate(
    mode: Literal["contains_all", "contains_any"],
    pattern_items: Sequence[Any],
) -> Any:
    patterns = list(pattern_items)

    def predicate(candidate: list[Any]) -> bool:
        if mode == "contains_all":
            return all(item in candidate for item in patterns)
        return any(item in candidate for item in patterns)

    return predicate


async def _delta_debug_handler(args: DeltaDebugArgs, context: ToolContext) -> str:
    try:
        if args.predicate in ("contains_all", "contains_any"):
            if not args.pattern_items:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "DELTA_DEBUG_INVALID",
                            "message": f"{args.predicate} 谓词需要非空 pattern_items",
                        },
                        "next_action": "提供 pattern_items 或改用 failure_signature 谓词",
                    }
                )
            predicate: Any = _pattern_predicate(args.predicate, args.pattern_items)
        else:
            if args.argv:
                argv = list(args.argv)
            elif args.command and args.command.strip():
                argv = shell_argv(args.command)
            else:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "DELTA_DEBUG_INVALID",
                            "message": "failure_signature 谓词需要 argv 或 command",
                        },
                        "next_action": "提供 argv/command 与 expected_signature",
                    }
                )
            if not args.expected_signature:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "DELTA_DEBUG_INVALID",
                            "message": "failure_signature 谓词需要 expected_signature",
                        },
                        "next_action": "提供 {case, exit_code?, error_line?, rule?}",
                    }
                )
            try:
                expected = FailureSignature.model_validate(args.expected_signature)
            except ValidationError as exc:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "DELTA_DEBUG_INVALID",
                            "message": f"expected_signature 不合法：{exc}",
                        },
                    }
                )
            predicate = FailureSignaturePredicate(
                argv,
                expected,
                root=Path(context.root),
                context=context,
                timeout_seconds=args.timeout_seconds,
                input_placeholder=args.input_placeholder,
                case_name=expected.case,
            )
        debugger = DeltaDebugger(max_steps=args.max_steps)
        result = await debugger.reduce(args.items, predicate)
    except DeltaDebugError as exc:
        return _error(exc)
    payload = result.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _differential_test_handler(args: DifferentialTestArgs, context: ToolContext) -> str:
    try:
        old = spec_from_argv_or_command("old", args.old_argv, args.old_command)
        new = spec_from_argv_or_command("new", args.new_argv, args.new_command)
        cases = []
        for index, raw in enumerate(args.cases, start=1):
            try:
                cases.append(build_case(raw, index))
            except ValidationError as exc:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "DIFF_INVALID",
                            "message": f"用例 {index} 不合法：{exc}",
                        },
                    }
                )
        tester = DifferentialTester(Path(context.root), context=context)
        report = await tester.compare(
            old,
            new,
            cases,
            repeat=args.repeat,
            timeout_seconds=args.timeout_seconds,
        )
    except DiffProbeError as exc:
        return _error(exc)
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


def register_localize_tools(registry: ToolRegistry) -> None:
    """把定位类工具（git_bisect_locate / delta_debug / differential_test）注册到工具表。"""
    registry.register(
        Tool(
            name="git_bisect_locate",
            description=_GIT_BISECT_LOCATE_DESCRIPTION,
            args_model=GitBisectLocateArgs,
            handler=_git_bisect_locate_handler,
        )
    )
    registry.register(
        Tool(
            name="delta_debug",
            description=_DELTA_DEBUG_DESCRIPTION,
            args_model=DeltaDebugArgs,
            handler=_delta_debug_handler,
        )
    )
    registry.register(
        Tool(
            name="differential_test",
            description=_DIFFERENTIAL_TEST_DESCRIPTION,
            args_model=DifferentialTestArgs,
            handler=_differential_test_handler,
        )
    )
