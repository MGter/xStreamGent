"""工具输出留底与回读：result_read / result_search。

长工具输出被精简或裁剪（:mod:`xsgent.agent.output_filter` 或 :func:`spill_output`）时，
完整原文（已脱敏）保存到 ``<留底目录>/tool-outputs/<ref>.txt``，ref 形如 ``out-3``。
留底目录优先用 ``ToolContext.spill_dir``（Agent 按会话设置为会话目录），没有时用本进程临时目录。
模型通过 ref 用 ``result_read`` 分页读取、用 ``result_search`` 正则搜索原文。
"""

from __future__ import annotations

import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry, format_numbered_lines

SPILL_SUBDIR = "tool-outputs"
REF_PATTERN = re.compile(r"out-(\d+)")
DEFAULT_SPILL_BUDGET_CHARS = 8_000
MAX_SEARCH_LINE_CHARS = 500
MAX_SEARCH_OUTPUT_CHARS = 30_000

_lock = threading.Lock()
_next_index: dict[Path, int] = {}  # 留底目录 → 下一个可用编号
_process_dir: Path | None = None  # 没有会话目录时用的本进程临时目录


def session_spill_dir(session_path: Path) -> Path:
    """会话文件 ``<id>.jsonl`` 旁边的同名目录，作为该会话的留底目录。"""
    return session_path.with_suffix("")


def _default_dir() -> Path:
    global _process_dir
    with _lock:
        if _process_dir is None:
            _process_dir = Path(tempfile.mkdtemp(prefix="xsgent-outputs-"))
        return _process_dir


def spill_root(context: ToolContext) -> Path:
    """当前上下文的留底文件目录（``.../tool-outputs``）。"""
    base = context.spill_dir if context.spill_dir is not None else _default_dir()
    return base / SPILL_SUBDIR


def _scan_max_index(directory: Path) -> int:
    highest = 0
    if directory.is_dir():
        for path in directory.glob("out-*.txt"):
            match = REF_PATTERN.fullmatch(path.stem)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest


def save_spill(context: ToolContext, text: str) -> str:
    """把完整输出写入留底目录，返回 ref（如 ``out-3``）。"""
    directory = spill_root(context)
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        index = _next_index.get(directory)
        if index is None:
            index = _scan_max_index(directory) + 1
        while True:
            path = directory / f"out-{index}.txt"
            try:
                with path.open("x", encoding="utf-8", newline="") as handle:
                    handle.write(text)
            except FileExistsError:  # 其他进程/会话恢复后已占用这个编号
                index += 1
                continue
            break
        _next_index[directory] = index + 1
    return f"out-{index}"


def spill_notice(ref: str, line_count: int) -> str:
    """附在精简结果末尾，告诉模型如何回读原文。"""
    return f"完整输出已留底：ref={ref}（{line_count} 行），用 result_read / result_search 查看"




@dataclass(frozen=True)
class SpillHandle:
    """Write-Through 分页固化后的有界句柄与降级状态。"""

    ref: str | None
    line_count: int
    char_count: int
    spilled: bool
    degraded_reason: str | None = None


def write_through_spill(
    text: str,
    context: ToolContext,
    *,
    budget: int = DEFAULT_SPILL_BUDGET_CHARS,
    already_spilled: bool = False,
) -> tuple[str, SpillHandle]:
    """脱敏长输出，超预算时写入留底并返回有界正文与 SpillHandle；失败显式降级。"""
    from xsgent.agent.output_filter import head_tail, redact

    redacted = redact(text)
    char_count = len(redacted)
    line_count = len(redacted.splitlines())
    if char_count <= budget:
        return redacted, SpillHandle(
            ref=None,
            line_count=line_count,
            char_count=char_count,
            spilled=False,
        )
    compacted, _ = head_tail(redacted, budget)
    if already_spilled:
        return compacted, SpillHandle(
            ref=None,
            line_count=line_count,
            char_count=char_count,
            spilled=True,
        )
    try:
        ref = save_spill(context, redacted)
    except OSError as exc:
        degraded_notice = (
            f"[留底写入失败（{type(exc).__name__}），已降级为有界截断视图，"
            "无法使用 result_read / result_search 回读]"
        )
        return f"{compacted}\n{degraded_notice}", SpillHandle(
            ref=None,
            line_count=line_count,
            char_count=char_count,
            spilled=False,
            degraded_reason=f"spill_write_failed:{type(exc).__name__}",
        )
    if context.telemetry is not None:
        context.telemetry.spill_ref = ref
        if context.telemetry.cmd is not None and context.telemetry.cmd.spill_ref is None:
            context.telemetry.cmd.spill_ref = ref
    return f"{compacted}\n{spill_notice(ref, line_count)}", SpillHandle(
        ref=ref,
        line_count=line_count,
        char_count=char_count,
        spilled=True,
    )


def spill_output(
    text: str,
    context: ToolContext,
    *,
    budget: int = DEFAULT_SPILL_BUDGET_CHARS,
    already_spilled: bool = False,
) -> str:
    """脱敏长输出，超预算时按 head-tail 裁剪并留底原文到 ``tool-outputs/``。

    ``already_spilled=True`` 时仅脱敏并按 head-tail 裁剪，不重复写入第二份留底文件。
    """
    rendered, _handle = write_through_spill(
        text,
        context,
        budget=budget,
        already_spilled=already_spilled,
    )
    return rendered


def load_spill(context: ToolContext, ref: str) -> str:
    """按 ref 读取留底原文。"""
    ref = ref.strip()
    if not REF_PATTERN.fullmatch(ref):
        raise ToolError(f"ref 不合法：{ref!r}，应形如 out-3")
    path = spill_root(context) / f"{ref}.txt"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ToolError(f"找不到留底输出 {ref}（可能属于其他会话或已被清理）") from exc
    except OSError as exc:
        raise ToolError(f"读取留底输出 {ref} 失败：{exc}") from exc


class ResultReadArgs(BaseModel):
    """分页读取一次被精简的工具输出原文。"""

    ref: str = Field(description="工具结果里给出的留底编号，如 out-3")
    offset: int = Field(default=1, ge=1, description="起始行号（从 1 开始）")
    limit: int = Field(default=200, ge=1, le=2000, description="最多读取多少行")


class ResultSearchArgs(BaseModel):
    """在一次被精简的工具输出原文里按正则搜索。"""

    ref: str = Field(description="工具结果里给出的留底编号，如 out-3")
    pattern: str = Field(description="Python 正则表达式")
    context: int = Field(default=2, ge=0, le=20, description="每处匹配前后各显示几行")
    max_matches: int = Field(default=50, ge=1, le=500, description="最多返回多少处匹配")
    ignore_case: bool = Field(default=False, description="是否忽略大小写")


async def _result_read(args: ResultReadArgs, context: ToolContext) -> str:
    text = load_spill(context, args.ref)
    return format_numbered_lines(text, offset=args.offset, limit=args.limit)


def _clip(line: str) -> str:
    if len(line) <= MAX_SEARCH_LINE_CHARS:
        return line
    return line[:MAX_SEARCH_LINE_CHARS] + f"…[本行共 {len(line)} 字符]"


async def _result_search(args: ResultSearchArgs, context: ToolContext) -> str:
    text = load_spill(context, args.ref)
    try:
        regex = re.compile(args.pattern, re.IGNORECASE if args.ignore_case else 0)
    except re.error as exc:
        raise ToolError(f"正则表达式不合法：{exc}") from exc
    lines = text.splitlines()
    hits = [number for number, line in enumerate(lines, start=1) if regex.search(line)]
    if not hits:
        return f"{args.ref} 共 {len(lines)} 行，没有匹配 {args.pattern!r} 的行"
    shown_hits = hits[: args.max_matches]
    hit_set = set(shown_hits)
    out: list[str] = [f"{args.ref} 共 {len(lines)} 行，匹配 {len(hits)} 行："]
    last = 0  # 已输出到的行号
    used = len(out[0])
    truncated = False
    for number in shown_hits:
        start = max(number - args.context, last + 1)
        end = min(number + args.context, len(lines))
        if last and start > last + 1:
            out.append("--")
        for current in range(start, end + 1):
            marker = ":" if current in hit_set else "-"
            rendered = f"{current:>6}{marker}\t{_clip(lines[current - 1])}"
            if used + len(rendered) + 1 > MAX_SEARCH_OUTPUT_CHARS:
                truncated = True
                break
            out.append(rendered)
            used += len(rendered) + 1
            last = current
        if truncated:
            break
    if truncated:
        out.append(f"...[输出过长已截断；用 result_read ref={args.ref} offset={last + 1} 继续]")
    elif len(hits) > len(shown_hits):
        out.append(f"...[仅显示前 {len(shown_hits)} 处匹配；共 {len(hits)} 处，可收窄 pattern]")
    return "\n".join(out)


def register_result_tools(registry: ToolRegistry) -> None:
    """注册 result_read / result_search。"""
    registry.register(
        Tool(
            name="result_read",
            description=(
                "按 ref（如 out-3）分页读取被精简或留底的工具输出原文，返回带行号的内容。"
                "工具输出过长时只返回摘要或首尾，并给出 ref；需要看省略部分时用它。"
                "只读，不需要审批。"
            ),
            args_model=ResultReadArgs,
            handler=_result_read,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="result_search",
            description=(
                "在 ref（如 out-3）对应的命令输出原文里按正则搜索，返回带行号与上下文的匹配行"
                "（匹配行用 “:”、上下文行用 “-” 标记）。只读，不需要审批。"
            ),
            args_model=ResultSearchArgs,
            handler=_result_search,
            read_only=True,
        )
    )
