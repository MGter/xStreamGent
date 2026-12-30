"""Delta Debugging 缩减输入（设计 0024 §5 表第 2 行）。

经典 ddmin 算法在**保持同一失败特征**的前提下缩减候选输入集合（列表/行/元素）到
1-minimal 最小案例：

- 谓词可注入（同步或异步）；默认提供 :class:`FailureSignaturePredicate`，
  通过阶段 3 :func:`build_signature` 比较失败特征（用例名 + 退出码 + 关键错误行/规则）；
- 谓词返回 ``None``、抛异常、超时/被拒/命令缺失一律视为**不确定**，既不算失败也不算
  成功，绝不会把不确定误判为“已缩减”；
- 返回最小案例、缩掉的元素、缩减步骤、调用步数与剩余预算。
"""

from __future__ import annotations

import contextlib
import inspect
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from xsgent.agent.toolchain.replay import FailureSignature, build_signature
from xsgent.agent.toolchain.runner import CheckRunner, ExecSpec, SandboxedRunner
from xsgent.agent.toolchain.worker import run_thread_settled
from xsgent.agent.tools import ToolContext

ItemT = TypeVar("ItemT")
Predicate = Callable[[list[Any]], bool | Awaitable[bool | None] | None]
DeltaPredicate = Callable[[Sequence[Any]], bool | Awaitable[bool | None] | None]

DD_INPUT_RELATIVE_DIR = Path(".xsgent") / "localize" / "inputs"


class DeltaDebugError(Exception):
    """Delta Debugging 错误（如参数不合法）。"""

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


class ReductionRecord(BaseModel):
    """一次被接受的缩减记录：保留了什么、缩掉了什么。"""

    step: int
    action: Literal["subset", "complement"]
    kept_size: int
    removed: list[Any] = Field(default_factory=list)


class DeltaDebugResult(BaseModel):
    """Delta Debugging 结果：最小案例、缩掉的部分、步数与预算。"""

    status: Literal["minimal", "budget_exhausted", "inconclusive", "no_failure"]
    original: list[Any]
    minimal: list[Any] | None = None
    removed: list[Any] = Field(default_factory=list)
    reductions: list[ReductionRecord] = Field(default_factory=list)
    steps: int = 0
    budget: dict[str, int] = Field(default_factory=dict)
    inconclusive_checks: int = 0
    cache_hits: int = 0
    note: str = ""


class _BudgetExceeded(Exception):
    """内部信号：谓词调用预算耗尽。"""


def _split_chunks(items: Sequence[Any], parts: int) -> list[list[Any]]:
    """把序列尽量均匀地切成 parts 个连续块（经典 ddmin 的划分方式）。"""
    count = max(1, min(parts, len(items)))
    size, remainder = divmod(len(items), count)
    chunks: list[list[Any]] = []
    start = 0
    for index in range(count):
        width = size + (1 if index < remainder else 0)
        chunks.append(list(items[start : start + width]))
        start += width
    return [chunk for chunk in chunks if chunk]


def _subtract(items: Sequence[Any], chunk: Sequence[Any]) -> list[Any]:
    """多重集合差：从 items 中按出现次数移除 chunk 里的每个元素（保持原顺序）。"""
    remaining = list(items)
    for value in chunk:
        for index, candidate in enumerate(remaining):
            if candidate == value:
                del remaining[index]
                break
    return remaining


def _cache_key(items: Sequence[Any]) -> str:
    """给候选输入生成稳定的缓存键。"""
    try:
        return json.dumps(list(items), ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(list(items))


class DeltaDebugger:
    """ddmin 缩减器：保持谓词为 True（同一失败）的前提下求 1-minimal 案例。"""

    def __init__(self, *, max_steps: int = 200) -> None:
        if max_steps < 1:
            raise DeltaDebugError("DELTA_DEBUG_INVALID", "max_steps 必须 >= 1")
        self.max_steps = max_steps

    async def reduce(
        self,
        items: Sequence[Any],
        predicate: Predicate,
    ) -> DeltaDebugResult:
        """用 ddmin 缩减 items，使 predicate(minimal) 仍为 True 且 1-minimal。"""
        original = list(items)
        used = 0
        inconclusive = 0
        cache_hits = 0
        cache: dict[str, bool] = {}

        async def evaluate(candidate: list[Any]) -> bool | None:
            nonlocal used, inconclusive, cache_hits
            key = _cache_key(candidate)
            if key in cache:
                cache_hits += 1
                return cache[key]
            if used >= self.max_steps:
                raise _BudgetExceeded
            used += 1
            try:
                raw = predicate(list(candidate))
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception:
                inconclusive += 1
                return None
            if raw is True:
                cache[key] = True
                return True
            if raw is False:
                cache[key] = False
                return False
            # None 或非布尔返回值：不确定，不缓存、不视为失败/成功
            inconclusive += 1
            return None

        def budget() -> dict[str, int]:
            return {
                "max_steps": self.max_steps,
                "used_steps": used,
                "remaining_steps": max(0, self.max_steps - used),
            }

        try:
            initial = await evaluate(original)
        except _BudgetExceeded:
            return DeltaDebugResult(
                status="budget_exhausted",
                original=original,
                minimal=None,
                steps=used,
                budget=budget(),
                inconclusive_checks=inconclusive,
                cache_hits=cache_hits,
                note="探测预算不足以对完整输入做初始判定，未进行任何缩减",
            )
        if initial is None:
            return DeltaDebugResult(
                status="inconclusive",
                original=original,
                minimal=None,
                steps=used,
                budget=budget(),
                inconclusive_checks=inconclusive,
                cache_hits=cache_hits,
                note="完整输入的判定不确定（谓词报错/返回 None/超时），不声称任何缩减结果",
            )
        if initial is False:
            return DeltaDebugResult(
                status="no_failure",
                original=original,
                minimal=None,
                steps=used,
                budget=budget(),
                inconclusive_checks=inconclusive,
                cache_hits=cache_hits,
                note="完整输入本身不满足失败谓词，无需缩减",
            )

        current = original
        removed_total: list[Any] = []
        reductions: list[ReductionRecord] = []
        parts = 2
        try:
            while len(current) >= 2:
                chunks = _split_chunks(current, parts)
                reduced = False
                # 先尝试子集：某个分块本身仍失败
                for chunk in chunks:
                    if len(chunk) == len(current):
                        continue
                    verdict = await evaluate(chunk)
                    if verdict is True:
                        removed = _subtract(current, chunk)
                        current = chunk
                        removed_total.extend(removed)
                        reductions.append(
                            ReductionRecord(
                                step=len(reductions) + 1,
                                action="subset",
                                kept_size=len(current),
                                removed=removed,
                            )
                        )
                        parts = max(parts - 1, 2)
                        reduced = True
                        break
                # 再尝试补集：去掉某个分块后剩余仍失败
                if not reduced:
                    for chunk in chunks:
                        complement = _subtract(current, chunk)
                        if len(complement) == len(current):
                            continue
                        verdict = await evaluate(complement)
                        if verdict is True:
                            current = complement
                            removed_total.extend(chunk)
                            reductions.append(
                                ReductionRecord(
                                    step=len(reductions) + 1,
                                    action="complement",
                                    kept_size=len(current),
                                    removed=list(chunk),
                                )
                            )
                            parts = max(parts - 1, 2)
                            reduced = True
                            break
                if not reduced:
                    if parts >= len(current):
                        break
                    parts = min(len(current), parts * 2)
        except _BudgetExceeded:
            return DeltaDebugResult(
                status="budget_exhausted",
                original=original,
                minimal=current,
                removed=removed_total,
                reductions=reductions,
                steps=used,
                budget=budget(),
                inconclusive_checks=inconclusive,
                cache_hits=cache_hits,
                note=(
                    "探测预算耗尽：当前结果是已确认保持同一失败的较小输入，"
                    "但尚未证明 1-minimal；可增大 max_steps 后继续"
                ),
            )

        if inconclusive:
            note = (
                f"缩减结束：已接受的缩减均保持同一失败，但过程中有 {inconclusive} 次谓词判定"
                "不确定（未用于接受缩减，相关移除/子集尚未被证伪），不能断言严格 1-minimal"
            )
        else:
            note = "已缩减到 1-minimal（任何单个元素移除或子集都不再保持同一失败）"
        return DeltaDebugResult(
            status="minimal",
            original=original,
            minimal=current,
            removed=removed_total,
            reductions=reductions,
            steps=used,
            budget=budget(),
            inconclusive_checks=inconclusive,
            cache_hits=cache_hits,
            note=note,
        )


class FailureSignaturePredicate:
    """默认谓词：运行命令并把输入写入文件，比较失败特征是否与目标一致。

    - 目标失败特征由阶段 3 :class:`FailureSignature` 构造（用例名 + 退出码 + 关键错误行/规则）；
    - 输入写入 ``.xsgent/localize/inputs/`` 下的临时文件，argv 中的 ``{input}`` 占位符替换为
      该路径；若 argv 没有占位符则把路径追加到末尾；
    - 超时、被拒、命令缺失、启动错误或退出码为 0 时不认为保持失败：前三者返回 ``None``
      （不确定），退出码 0 返回 ``False``（失败未复现）。
    """

    def __init__(
        self,
        argv: Sequence[str],
        expected: FailureSignature,
        *,
        root: Path,
        runner: CheckRunner | None = None,
        context: ToolContext | None = None,
        timeout_seconds: float = 30.0,
        input_placeholder: str = "{input}",
        join_with: str = "\n",
        case_name: str | None = None,
    ) -> None:
        if not argv:
            raise DeltaDebugError("DELTA_DEBUG_INVALID", "默认谓词需要非空 argv")
        self.argv = list(argv)
        self.expected = expected
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self.context = context
        self.timeout_seconds = timeout_seconds
        self.input_placeholder = input_placeholder
        self.join_with = join_with
        self.case_name = case_name or expected.case

    async def __call__(self, items: Sequence[Any]) -> bool | None:
        text = self.join_with.join(str(item) for item in items)
        if items:
            text += self.join_with
        input_dir = self.root / DD_INPUT_RELATIVE_DIR
        input_path = input_dir / f"dd-{uuid.uuid4().hex[:10]}.txt"

        def _write_input() -> None:
            input_dir.mkdir(parents=True, exist_ok=True)
            input_path.write_text(text, encoding="utf-8")

        try:
            await run_thread_settled(_write_input)
            replaced = False
            argv: list[str] = []
            for token in self.argv:
                if self.input_placeholder in token:
                    replaced = True
                    argv.append(token.replace(self.input_placeholder, str(input_path)))
                else:
                    argv.append(token)
            if not replaced:
                argv.append(str(input_path))
            spec = ExecSpec(
                name=self.case_name,
                source="delta-debug",
                argv=argv,
                timeout_seconds=self.timeout_seconds,
            )
            context = self.context or ToolContext(root=self.root, confine=False)
            raw = await self.runner.run(spec, context)
        finally:
            with contextlib.suppress(OSError):
                await run_thread_settled(input_path.unlink)
        if raw.timed_out or raw.denied or raw.missing or raw.error is not None:
            return None
        if raw.exit_code == 0:
            return False
        output = "\n".join(part for part in (raw.stdout, raw.stderr) if part)
        observed = build_signature(
            self.case_name,
            exit_code=raw.exit_code,
            output=output,
        )
        return observed.matches(self.expected)
