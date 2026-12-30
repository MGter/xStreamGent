"""变异测试与基于性质的测试（设计 0024 §5 表第 4 行）。

- **变异测试**：对目标 Python 源文件在隔离副本（工作区 `.xsgent/analysis/` 下的临时目录）中
  做确定性变异（比较运算替换、布尔运算取反、边界常量 ±1、条件取反），逐个运行指定测试/检查
  （可注入 ``CheckRunner``），记录被测测试未发现（存活）的变异体与位置。存活变异体不自动判定
  为等价变异，留给模型逐条识别并补充真正缺少的断言。真实工作区文件绝不修改。
- **基于性质的测试**：内置确定性边界输入生成器（数值/字符串/集合/时间，固定 seed），也可显式
  传输入或注入调用函数与谓词（幂等、单调、输出不变式等）；失败时保存反例（输入 + 输出 + 证据
  引用）。命令模式经公共执行层运行 ``argv``/``command``（可用 ``{input}`` 占位符），支持
  ``exit_zero``、``idempotent``、``output_contains`` 性质。
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import inspect
import json
import random
import shutil
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from xsgent.agent.git_state import ensure_excluded, open_repo
from xsgent.agent.toolchain.runner import CheckRunner, ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.toolchain.worker import run_thread_settled
from xsgent.agent.tools import ToolContext, shell_argv
from xsgent.agent.worktrees import atomic_write_json

ANALYSIS_RELATIVE_DIR = Path(".xsgent") / "analysis"
MUTATION_COPY_PREFIX = "mutation-"
COUNTEREXAMPLE_RELATIVE_DIR = ANALYSIS_RELATIVE_DIR / "counterexamples"
MAX_OUTPUT_EXCERPT = 400
MAX_EVIDENCE_OUTPUT = 1500

ERR_MUTATION_NOT_FOUND = "MUTATION_TARGET_NOT_FOUND"
ERR_MUTATION_INVALID = "MUTATION_INVALID"
ERR_MUTATION_PARSE = "MUTATION_PARSE_FAILED"
ERR_MUTATION_EXECUTION = "MUTATION_EXECUTION_FAILED"
ERR_PROPERTY_INVALID = "PROPERTY_INVALID"

MutationKind = Literal["comparison", "boolean", "constant", "condition"]
MutantStatus = Literal["killed", "survived", "error"]
InputKind = Literal["numeric", "string", "collection", "time"]
PropertyMode = Literal["exit_zero", "idempotent", "output_contains"]
PropertyInvoke = Callable[[Any], Any | Awaitable[Any]]
PropertyPredicate = Callable[[Any, Any], bool | Awaitable[bool]]

_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    ".xsgent",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
    "target",
)


class MutationError(Exception):
    """变异测试/性质测试错误：带稳定错误码与恢复建议。"""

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


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _clip(text: str, limit: int = MAX_OUTPUT_EXCERPT) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


# ---------------------------------------------------------------------------
# 变异生成（确定性 AST 变换）
# ---------------------------------------------------------------------------


class MutantSpec(BaseModel):
    """一个确定性变异体描述；``source`` 为变异后的完整源码（不进入对外序列化）。"""

    mutant_id: str
    kind: MutationKind
    line: int
    column: int
    description: str
    original: str = ""
    mutated: str = ""
    source: str = Field(default="", exclude=True)


class MutantResult(BaseModel):
    """单个变异体在隔离副本中的测试结果。"""

    mutant_id: str
    kind: MutationKind
    line: int
    column: int
    description: str
    original: str = ""
    mutated: str = ""
    status: MutantStatus
    exit_code: int | None = None
    output_excerpt: str = ""
    duration_ms: int = 0


class MutationRequest(BaseModel):
    """一次变异测试请求：目标文件与测试/检查命令。"""

    target_file: str = Field(description="工作区内相对路径的目标 Python 源文件。")
    argv: list[str] | None = Field(
        default=None, description="测试/检查命令 argv 数组（不经 shell）；与 command 二选一。"
    )
    command: str | None = Field(
        default=None,
        description="测试/检查命令字符串（经平台 shell 包装）；与 argv 二选一。",
    )
    kinds: list[MutationKind] = Field(
        default_factory=lambda: ["comparison", "boolean", "constant", "condition"],
        description="启用的变异类别：comparison/boolean/constant/condition。",
    )
    max_mutants: int = Field(
        default=32, ge=1, le=500, description="最多评估多少个变异体（确定性截断）。"
    )
    timeout_seconds: float = Field(
        default=60.0, gt=0, le=600.0, description="每个变异体单次测试超时秒数。"
    )

    @model_validator(mode="after")
    def _check_command(self) -> MutationRequest:
        if not (self.argv or self.command):
            raise ValueError("必须提供 argv 或 command 之一")
        if not self.kinds:
            raise ValueError("kinds 不能为空")
        return self


class MutationReport(BaseModel):
    """变异测试报告：存活变异体与位置供模型识别等价变异/补充断言。"""

    status: Literal["completed", "no_mutants"]
    target_file: str
    total_mutants: int
    killed: int
    survived: int
    errors: int
    mutants: list[MutantResult] = Field(default_factory=list)
    survivors: list[MutantSpec] = Field(default_factory=list)
    budget: dict[str, int] = Field(default_factory=dict)
    isolated_copy: bool = True
    workspace_unchanged: bool = True
    note: str = ""


_COMPARE_SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
_OP_SYMBOL: dict[type[ast.cmpop], str] = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.In: "in",
    ast.NotIn: "not in",
    ast.Is: "is",
    ast.IsNot: "is not",
}


class _MutantTransformer(ast.NodeTransformer):
    """按目标节点位置精确应用一次 AST 变换。"""

    def __init__(self, spec: MutantSpec, *, node_type: type[ast.AST], op_index: int = 0) -> None:
        self.spec = spec
        self.node_type = node_type
        self.op_index = op_index
        self.applied = False

    def _matches(self, node: ast.AST) -> bool:
        return (
            not self.applied
            and isinstance(node, self.node_type)
            and getattr(node, "lineno", -1) == self.spec.line
            and getattr(node, "col_offset", -1) == self.spec.column
        )

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if self._matches(node) and node.ops and -len(node.ops) <= self.op_index < len(node.ops):
            index = self.op_index if self.op_index >= 0 else len(node.ops) + self.op_index
            original_op = type(node.ops[index])
            swap = _COMPARE_SWAP.get(original_op)
            if swap is not None:
                node.ops[index] = swap()
                self.applied = True
        return self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        if self._matches(node):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            self.applied = True
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if self._matches(node) and isinstance(node.op, ast.Not):
            self.applied = True
            return self.generic_visit(node.operand)
        return self.generic_visit(node)

    def visit_If(self, node: ast.If) -> ast.AST:
        if self._matches(node):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
            self.applied = True
        return self.generic_visit(node)

    def visit_While(self, node: ast.While) -> ast.AST:
        if self._matches(node):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
            self.applied = True
        return self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> ast.AST:
        if self._matches(node):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
            self.applied = True
        return self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if self._matches(node) and isinstance(node.value, int) and not isinstance(node.value, bool):
            delta = 1 if self.op_index >= 0 else -1
            node.value = node.value + delta
            self.applied = True
        return node


def generate_mutants(
    source: str,
    *,
    kinds: Sequence[MutationKind] | None = None,
    max_mutants: int = 32,
) -> list[MutantSpec]:
    """对 Python 源码做确定性 AST 变异，返回按位置排序的变异体列表。"""
    default_kinds: set[MutationKind] = {"comparison", "boolean", "constant", "condition"}
    enabled = set(kinds) if kinds is not None else default_kinds
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise MutationError(
            ERR_MUTATION_PARSE,
            f"目标源文件无法解析：{exc}",
            next_action="确认目标文件是合法 Python 源码",
        ) from exc

    # 每条候选：(line, col, order, node_type, op_index, spec)
    candidates: list[tuple[int, int, int, type[ast.AST], int, MutantSpec]] = []
    nodes = sorted(
        (node for node in ast.walk(tree) if hasattr(node, "lineno")),
        key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)),
    )
    for node in nodes:
        line = int(getattr(node, "lineno", 0))
        column = int(getattr(node, "col_offset", 0))
        if isinstance(node, ast.Compare) and "comparison" in enabled:
            for op_index, op in enumerate(node.ops):
                op_type = type(op)
                if op_type not in _COMPARE_SWAP:
                    continue
                original = _OP_SYMBOL.get(op_type, op_type.__name__)
                mutated = _OP_SYMBOL.get(_COMPARE_SWAP[op_type], "?")
                spec = MutantSpec(
                    mutant_id="",
                    kind="comparison",
                    line=line,
                    column=column,
                    description=f"比较运算替换：{original} → {mutated}",
                    original=original,
                    mutated=mutated,
                )
                candidates.append((line, column, len(candidates), ast.Compare, op_index, spec))
        elif isinstance(node, ast.BoolOp) and "boolean" in enabled:
            original = "and" if isinstance(node.op, ast.And) else "or"
            mutated = "or" if original == "and" else "and"
            spec = MutantSpec(
                mutant_id="",
                kind="boolean",
                line=line,
                column=column,
                description=f"布尔运算取反：{original} → {mutated}",
                original=original,
                mutated=mutated,
            )
            candidates.append((line, column, len(candidates), ast.BoolOp, 0, spec))
        elif (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and "boolean" in enabled
        ):
            spec = MutantSpec(
                mutant_id="",
                kind="boolean",
                line=line,
                column=column,
                description="布尔取反消除：not → 原表达式",
                original="not",
                mutated="",
            )
            candidates.append((line, column, len(candidates), ast.UnaryOp, 0, spec))
        elif isinstance(node, ast.If) and "condition" in enabled:
            spec = MutantSpec(
                mutant_id="",
                kind="condition",
                line=line,
                column=column,
                description="条件取反：在测试表达式外加 not",
                original=ast.unparse(node.test),
                mutated=f"not ({ast.unparse(node.test)})",
            )
            candidates.append((line, column, len(candidates), ast.If, 0, spec))
        elif isinstance(node, ast.While) and "condition" in enabled:
            spec = MutantSpec(
                mutant_id="",
                kind="condition",
                line=line,
                column=column,
                description="条件取反：在测试表达式外加 not",
                original=ast.unparse(node.test),
                mutated=f"not ({ast.unparse(node.test)})",
            )
            candidates.append((line, column, len(candidates), ast.While, 0, spec))
        elif isinstance(node, ast.IfExp) and "condition" in enabled:
            spec = MutantSpec(
                mutant_id="",
                kind="condition",
                line=line,
                column=column,
                description="条件取反：在测试表达式外加 not",
                original=ast.unparse(node.test),
                mutated=f"not ({ast.unparse(node.test)})",
            )
            candidates.append((line, column, len(candidates), ast.IfExp, 0, spec))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
            and "constant" in enabled
        ):
            for delta, label in ((1, "+1"), (-1, "-1")):
                spec = MutantSpec(
                    mutant_id="",
                    kind="constant",
                    line=line,
                    column=column,
                    description=f"边界常量调整：{node.value} → {node.value + delta} ({label})",
                    original=str(node.value),
                    mutated=str(node.value + delta),
                )
                op_index = 1 if delta == 1 else -1
                candidates.append((line, column, len(candidates), ast.Constant, op_index, spec))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    mutants: list[MutantSpec] = []
    for _, _, _, node_type, op_index, spec in candidates:
        if len(mutants) >= max_mutants:
            break
        tree_copy = copy.deepcopy(tree)
        transformer = _MutantTransformer(spec, node_type=node_type, op_index=op_index)
        mutated_tree = transformer.visit(tree_copy)
        if not transformer.applied:
            continue
        ast.fix_missing_locations(mutated_tree)
        spec.source = ast.unparse(mutated_tree)
        digest = hashlib.sha256(
            f"{spec.kind}:{spec.line}:{spec.column}:{spec.description}:{spec.source}".encode()
        ).hexdigest()[:8]
        spec.mutant_id = f"M-{len(mutants) + 1:03d}-{digest}"
        mutants.append(spec)
    return mutants


# ---------------------------------------------------------------------------
# 变异测试执行
# ---------------------------------------------------------------------------


def _copy_workspace(src: Path, dst: Path) -> None:
    """把工作区复制到隔离临时目录（排除版本库/缓存/临时目录）。"""
    shutil.copytree(src, dst, ignore=_COPY_IGNORE, symlinks=True)


class MutationTester:
    """在隔离副本中逐个运行变异体并汇总存活清单。"""

    def __init__(
        self,
        root: Path,
        *,
        runner: CheckRunner | None = None,
        context: ToolContext | None = None,
        work_dir: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self.context = context
        self.work_dir = work_dir

    def _child_context(self, path: Path) -> ToolContext:
        if self.context is None:
            return ToolContext(root=path, confine=False)
        return ToolContext(
            root=path,
            confine=self.context.confine,
            policy=self.context.policy,
            provider=self.context.provider,
        )

    def _resolve_target(self, raw: str) -> Path:
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.root / candidate).resolve()
        try:
            rel = resolved.relative_to(self.root)
        except ValueError as exc:
            raise MutationError(
                ERR_MUTATION_INVALID,
                f"目标文件必须在工作区内：{raw!r}",
                next_action="提供工作区内相对路径",
            ) from exc
        if not resolved.is_file():
            raise MutationError(
                ERR_MUTATION_NOT_FOUND,
                f"目标文件不存在：{rel.as_posix()}",
                next_action="确认 target_file 是工作区内已存在的 Python 源文件",
            )
        return rel

    def _build_argv(self, request: MutationRequest) -> list[str]:
        if request.argv:
            return list(request.argv)
        if request.command and request.command.strip():
            return shell_argv(request.command)
        raise MutationError(ERR_MUTATION_INVALID, "必须提供 argv 或 command 之一")

    async def run(
        self,
        request: MutationRequest,
        *,
        context: ToolContext | None = None,
    ) -> MutationReport:
        """在隔离副本中评估目标文件的所有变异体。"""
        rel_target = self._resolve_target(request.target_file)
        target_abs = self.root / rel_target
        original_bytes = await asyncio.to_thread(target_abs.read_bytes)
        try:
            source = original_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MutationError(
                ERR_MUTATION_PARSE, f"目标文件不是 UTF-8 文本：{rel_target.as_posix()}"
            ) from exc
        mutants = generate_mutants(source, kinds=request.kinds, max_mutants=request.max_mutants)
        budget = {"max_mutants": request.max_mutants, "evaluated": 0}
        if not mutants:
            return MutationReport(
                status="no_mutants",
                target_file=rel_target.as_posix(),
                total_mutants=0,
                killed=0,
                survived=0,
                errors=0,
                budget=budget,
                note="目标文件在当前变异类别下未生成任何变异体。",
            )
        argv = self._build_argv(request)
        parent = self.work_dir or (self.root / ANALYSIS_RELATIVE_DIR)
        copy_dir = parent / f"{MUTATION_COPY_PREFIX}{uuid.uuid4().hex[:8]}"

        def _prepare_copy() -> None:
            parent.mkdir(parents=True, exist_ok=True)
            repo = open_repo(self.root, allow_shadow=False)
            if repo is not None:
                ensure_excluded(repo, "/.xsgent/")
            _copy_workspace(self.root, copy_dir)

        results: list[MutantResult] = []
        survivors: list[MutantSpec] = []
        try:
            await run_thread_settled(_prepare_copy)
            base_context = context or self.context
            child_context = self._child_context(copy_dir)
            if base_context is not None and context is not None:
                child_context = ToolContext(
                    root=copy_dir,
                    confine=context.confine,
                    policy=context.policy,
                    provider=context.provider,
                )
            for spec in mutants:
                await run_thread_settled(
                    (copy_dir / rel_target).write_text, spec.source, encoding="utf-8"
                )
                exec_spec = ExecSpec(
                    name=f"mutation-{spec.mutant_id}",
                    source="mutation",
                    argv=argv,
                    timeout_seconds=request.timeout_seconds,
                )
                raw = await self.runner.run(exec_spec, child_context)
                status, excerpt = self._classify(raw)
                result = MutantResult(
                    mutant_id=spec.mutant_id,
                    kind=spec.kind,
                    line=spec.line,
                    column=spec.column,
                    description=spec.description,
                    original=spec.original,
                    mutated=spec.mutated,
                    status=status,
                    exit_code=raw.exit_code,
                    output_excerpt=excerpt,
                    duration_ms=raw.duration_ms,
                )
                results.append(result)
                budget["evaluated"] = len(results)
                if status == "survived":
                    survivors.append(spec)
        finally:
            await run_thread_settled(shutil.rmtree, copy_dir, True)
        workspace_unchanged = (await asyncio.to_thread(target_abs.read_bytes)) == original_bytes
        killed = sum(1 for item in results if item.status == "killed")
        survived = sum(1 for item in results if item.status == "survived")
        errors = sum(1 for item in results if item.status == "error")
        note = (
            "存活变异体表示所指定测试/检查未发现该改动；存活不等于等价变异，"
            "请模型逐条判断是否为等价变异或测试缺少断言，并补充真正缺少的断言。"
        )
        if errors:
            note += f" 另有 {errors} 个变异体执行超时/被拒/出错，按不确定处理，不计入存活。"
        return MutationReport(
            status="completed",
            target_file=rel_target.as_posix(),
            total_mutants=len(results),
            killed=killed,
            survived=survived,
            errors=errors,
            mutants=results,
            survivors=survivors,
            budget=budget,
            workspace_unchanged=workspace_unchanged,
            note=note,
        )

    def _classify(self, raw: RawExecution) -> tuple[MutantStatus, str]:
        output = "\n".join(part for part in (raw.stdout, raw.stderr, raw.error or "") if part)
        excerpt = _clip(output)
        if raw.timed_out:
            return "error", "超时：结果不确定，不计入存活或杀死。" + excerpt
        if raw.denied or raw.missing or raw.error is not None:
            return "error", f"执行错误：{raw.error or '被拒绝/缺失'} {excerpt}".strip()
        if raw.exit_code == 0:
            return "survived", excerpt
        return "killed", excerpt


# ---------------------------------------------------------------------------
# 基于性质的测试
# ---------------------------------------------------------------------------


class PropertyFailure(BaseModel):
    """一条性质失败反例：输入、输出摘要与证据引用。"""

    property: str
    input: Any
    output_excerpt: str = ""
    detail: str = ""
    evidence_ref: str | None = None


class PropertyReport(BaseModel):
    """性质测试报告：可通过 / 失败反例 / 执行错误。"""

    status: Literal["passed", "failed", "error", "inconclusive"]
    property: str
    inputs_checked: int = 0
    counterexample: PropertyFailure | None = None
    failures: list[PropertyFailure] = Field(default_factory=list)
    budget: dict[str, int] = Field(default_factory=dict)
    note: str = ""


def boundary_inputs(kind: InputKind, *, seed: int = 0, extra: int = 0) -> list[Any]:
    """生成确定性边界输入：固定边界样例 + 固定 seed 的额外样例。"""
    if kind == "numeric":
        base: list[Any] = [0, 1, -1, 2, -2, 10, -10, 2**31 - 1, -(2**31), 10**9, 10**12, -(10**12)]
    elif kind == "string":
        base = [
            "",
            " ",
            "a",
            "0",
            "-1",
            "\n",
            "\t",
            "中文",
            "a" * 256,
            "a" * 4096,
            "ABC",
            "abc",
        ]
    elif kind == "collection":
        base = [[], [0], [1], [-1], [0, 0], [1, 2, 3], ["a"], ["", "a"]]
    else:  # time
        base = [0, 1, -1, 60, 3600, 86400, 2**31 - 1, 2**31, -(2**31)]
    rng = random.Random(seed)
    generated = list(base)
    for _ in range(max(0, extra)):
        if kind == "numeric":
            generated.append(rng.randint(-(10**6), 10**6))
        elif kind == "string":
            length = rng.randint(0, 24)
            generated.append("".join(rng.choice("abcXYZ012_- ") for _ in range(length)))
        elif kind == "collection":
            length = rng.randint(0, 5)
            generated.append([rng.randint(-10, 10) for _ in range(length)])
        else:
            generated.append(rng.randint(-(10**6), 10**9))
    return generated


def _ascii_repr(value: Any, limit: int = MAX_EVIDENCE_OUTPUT) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


class PropertyTester:
    """生成边界输入并检查可注入谓词；失败时保存反例与证据引用。"""

    def __init__(
        self,
        *,
        root: Path | None = None,
        max_cases: int = 200,
        evidence_dir: Path | None = None,
    ) -> None:
        self.root = root.resolve() if root is not None else None
        self.max_cases = max_cases
        self.evidence_dir = evidence_dir

    def _save_counterexample(
        self,
        name: str,
        index: int,
        failure: PropertyFailure,
    ) -> str | None:
        if self.root is None:
            return None
        base = self.evidence_dir or (self.root / COUNTEREXAMPLE_RELATIVE_DIR)
        try:
            base.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(
                f"{name}:{index}:{_ascii_repr(failure.input)}".encode()
            ).hexdigest()[:10]
            path = base / f"counterexample-{digest}.json"
            atomic_write_json(
                path,
                {
                    "property": failure.property,
                    "input": failure.input,
                    "output_excerpt": failure.output_excerpt,
                    "detail": failure.detail,
                },
            )
            rel = path.resolve().relative_to(self.root).as_posix()
            return rel
        except (OSError, ValueError):
            return None

    async def check(
        self,
        name: str,
        inputs: Sequence[Any],
        invoke: PropertyInvoke,
        predicate: PropertyPredicate,
        *,
        stop_on_first: bool = True,
    ) -> PropertyReport:
        """对每个输入调用 ``invoke`` 并用 ``predicate(input, output)`` 检查性质。"""
        bounded = list(inputs)[: max(0, self.max_cases)]
        failures: list[PropertyFailure] = []
        checked = 0
        invocation_errors = 0
        for index, value in enumerate(bounded):
            checked += 1
            try:
                output = invoke(value)
                if inspect.isawaitable(output):
                    output = await output
            except Exception as exc:  # 执行入口异常按不确定错误记录，不算通过
                invocation_errors += 1
                failure = PropertyFailure(
                    property=name,
                    input=value,
                    output_excerpt=_clip(f"执行入口异常：{exc}"),
                    detail="执行入口抛出异常，性质未验证（不确定，不算通过）",
                )
                failure.evidence_ref = self._save_counterexample(name, index, failure)
                failures.append(failure)
                if stop_on_first:
                    break
                continue
            try:
                held = predicate(value, output)
                if inspect.isawaitable(held):
                    held = await held
            except Exception as exc:
                invocation_errors += 1
                failure = PropertyFailure(
                    property=name,
                    input=value,
                    output_excerpt=_ascii_repr(output),
                    detail=f"谓词检查抛出异常：{exc}",
                )
                failure.evidence_ref = self._save_counterexample(name, index, failure)
                failures.append(failure)
                if stop_on_first:
                    break
                continue
            if not bool(held):
                failure = PropertyFailure(
                    property=name,
                    input=value,
                    output_excerpt=_ascii_repr(output),
                    detail="性质不成立：谓词返回 False",
                )
                failure.evidence_ref = self._save_counterexample(name, index, failure)
                failures.append(failure)
                if stop_on_first:
                    break
        budget = {
            "max_cases": max(0, self.max_cases),
            "checked": checked,
            "remaining": max(0, self.max_cases - checked),
        }
        if not failures:
            return PropertyReport(
                status="passed",
                property=name,
                inputs_checked=checked,
                budget=budget,
                note="全部已检查输入均满足性质；未覆盖的输入空间仍需需求/评审确认。",
            )
        status: Literal["failed", "error"] = (
            "error" if invocation_errors == len(failures) else "failed"
        )
        note = (
            "已保存反例（输入+输出+证据引用）。性质失败不等于已确认缺陷，"
            "请结合需求判断并补充真正缺少的测试断言。"
        )
        return PropertyReport(
            status=status,
            property=name,
            inputs_checked=checked,
            counterexample=failures[0],
            failures=failures,
            budget=budget,
            note=note,
        )


# ---------------------------------------------------------------------------
# 命令模式性质工具支持
# ---------------------------------------------------------------------------


class PropertyRequest(BaseModel):
    """命令模式的性质测试请求：边界输入 + argv/command + 性质类型。"""

    property: PropertyMode = Field(
        default="exit_zero",
        description="性质类型：exit_zero=所有输入退出码为 0；idempotent=两次运行输出一致；"
        "output_contains=输出均包含 pattern。",
    )
    pattern: str | None = Field(default=None, description="output_contains 性质要求的子串。")
    inputs: list[Any] | None = Field(
        default=None, description="显式输入列表（覆盖 generator）；值为字符串/数字/集合等。"
    )
    generator: InputKind | None = Field(
        default=None, description="边界输入生成器：numeric/string/collection/time。"
    )
    seed: int = Field(default=0, description="生成器确定性随机种子。")
    extra_inputs: int = Field(
        default=0, ge=0, le=50, description="在固定边界样例之外额外生成的样例数量。"
    )
    argv: list[str] | None = Field(
        default=None,
        description="命令 argv（不经 shell）；可用 {input} 占位符，无占位符时自动追加输入。",
    )
    command: str | None = Field(
        default=None, description="命令字符串（经平台 shell 包装）；与 argv 二选一。"
    )
    timeout_seconds: float = Field(default=60.0, gt=0, le=600.0, description="单次运行超时秒数。")
    max_cases: int = Field(default=50, ge=1, le=500, description="最多检查多少个输入。")

    @model_validator(mode="after")
    def _check(self) -> PropertyRequest:
        if not (self.argv or self.command):
            raise ValueError("必须提供 argv 或 command 之一")
        if self.inputs is None and self.generator is None:
            raise ValueError("必须提供 inputs 或 generator 之一")
        if self.property == "output_contains" and not self.pattern:
            raise ValueError("output_contains 性质需要 pattern")
        return self


def stringify_input(value: Any) -> str:
    """把任意输入转成命令行参数可用的字符串（字符串原样，其他 JSON/字符串化）。"""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def _substitute_input(argv: Sequence[str], text: str) -> list[str]:
    replaced = False
    result: list[str] = []
    for token in argv:
        if "{input}" in token:
            replaced = True
            result.append(token.replace("{input}", text))
        else:
            result.append(token)
    if not replaced:
        result.append(text)
    return result


class CommandPropertyTester:
    """经公共执行层运行命令并检查 exit_zero / idempotent / output_contains。"""

    def __init__(
        self,
        root: Path,
        *,
        runner: CheckRunner | None = None,
        context: ToolContext | None = None,
    ) -> None:
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self.context = context

    def _run_context(self, base: ToolContext | None) -> ToolContext:
        if base is None:
            return ToolContext(root=self.root, confine=False)
        return ToolContext(
            root=self.root,
            confine=base.confine,
            policy=base.policy,
            provider=base.provider,
        )

    async def run(
        self,
        request: PropertyRequest,
        *,
        context: ToolContext | None = None,
    ) -> PropertyReport:
        argv = list(request.argv) if request.argv else shell_argv(request.command or "")
        if not argv:
            raise MutationError(ERR_PROPERTY_INVALID, "命令 argv 为空")
        inputs = (
            list(request.inputs)
            if request.inputs is not None
            else boundary_inputs(
                request.generator or "numeric", seed=request.seed, extra=request.extra_inputs
            )
        )
        base_context = context or self.context
        exec_context = self._run_context(base_context)

        async def invoke(value: Any) -> dict[str, Any]:
            text = stringify_input(value)
            run_argv = _substitute_input(argv, text)
            raw = await self.runner.run(
                ExecSpec(
                    name="property-case",
                    source="property",
                    argv=run_argv,
                    timeout_seconds=request.timeout_seconds,
                ),
                exec_context,
            )
            outcome: dict[str, Any] = {
                "exit_code": raw.exit_code,
                "stdout": raw.stdout,
                "stderr": raw.stderr,
                "timed_out": raw.timed_out,
                "error": raw.error,
                "denied": raw.denied,
                "missing": raw.missing,
            }
            if request.property == "idempotent":
                second = await self.runner.run(
                    ExecSpec(
                        name="property-case-repeat",
                        source="property",
                        argv=run_argv,
                        timeout_seconds=request.timeout_seconds,
                    ),
                    exec_context,
                )
                outcome["second"] = {
                    "exit_code": second.exit_code,
                    "stdout": second.stdout,
                    "stderr": second.stderr,
                    "timed_out": second.timed_out,
                    "error": second.error,
                }
            return outcome

        def predicate(_value: Any, output: Any) -> bool:
            if not isinstance(output, dict):
                return False
            if output.get("timed_out") or output.get("error") is not None:
                return False
            if request.property == "exit_zero":
                return output.get("exit_code") == 0
            if request.property == "output_contains":
                text = f"{output.get('stdout', '')}\n{output.get('stderr', '')}"
                return (request.pattern or "") in text
            second = output.get("second") or {}
            return (
                output.get("exit_code") == second.get("exit_code")
                and output.get("stdout") == second.get("stdout")
                and output.get("stderr") == second.get("stderr")
                and bool(output.get("timed_out")) == bool(second.get("timed_out"))
            )

        tester = PropertyTester(root=self.root, max_cases=request.max_cases)
        return await tester.check(request.property, inputs, invoke, predicate)
