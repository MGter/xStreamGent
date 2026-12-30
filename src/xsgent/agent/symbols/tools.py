"""符号导航工具：outline / read_symbol / find_symbol。

只读、不经过 shell，路径受工作区 fence 约束（danger 模式除外）。
read_symbol 返回带行号的源码，并像 read_file 一样记入读写状态跟踪（之后可以直接 edit_file）。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from xsgent.agent.result_tools import spill_output
from xsgent.agent.symbols.languages import (
    MAX_PARSE_BYTES,
    SymbolError,
    describe_support,
    language_for,
    parse_file,
    parse_source,
    supported_extensions,
)
from xsgent.agent.symbols.model import (
    ParseResult,
    Symbol,
    collapse,
    find_matches,
    match_tier,
)
from xsgent.agent.tools import (
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    format_numbered_lines,
)

MAX_OUTLINE_LINES = 400
MAX_FIND_FILES = 300
MAX_FIND_RESULTS = 100
MAX_FIND_VISITED = 5000
MAX_FIND_READ_BYTES = 64 * 1024 * 1024
MAX_FIND_SECONDS = 15.0
MAX_CANDIDATES = 20
MAX_OUTLINE_SIGNATURE = 70  # 大纲里签名再截短一些，省 token


class OutlineArgs(BaseModel):
    """列出文件里的符号（类、函数、方法、HTML 元素、CSS 规则……）及行号范围。"""

    path: str = Field(description="文件路径，相对工作目录")


class ReadSymbolArgs(BaseModel):
    """按名字读取一个符号的完整源码。"""

    path: str = Field(description="文件路径，相对工作目录")
    name: str = Field(
        description=(
            "符号名，可以带限定：C++ 'ns::Foo::bar' / 'Foo::bar' / 'bar'，Python 'Agent._run' / "
            "'_run'，HTML '#app' / 'main' / 标题文字，CSS '.btn' / '@media (max-width: 600px)'"
        )
    )
    line: int | None = Field(
        default=None, ge=1, description="同名多个（重载等）时用来消歧：取包含这一行的那个符号"
    )


class FindSymbolArgs(BaseModel):
    """在工作区里按名字查找符号定义的位置。"""

    name: str = Field(description="符号名（可带限定，规则同 read_symbol）")
    path: str = Field(default=".", description="搜索的目录，相对工作目录；默认整个工作区")
    cursor: str | None = Field(
        default=None, description="部分结果的 next_cursor 原样传入，继续相同 name/path 的搜索"
    )


def _shown(path: Path, context: ToolContext) -> str:
    return context.display_path(path).as_posix()


def _parse(path: Path) -> ParseResult:
    try:
        return parse_file(path)
    except SymbolError as exc:
        raise ToolError(str(exc)) from exc


def _range(symbol: Symbol) -> str:
    if symbol.decl or symbol.start == symbol.end:
        return f"{symbol.start}" + (" decl" if symbol.decl else "")
    return f"{symbol.start}-{symbol.end}"


def render_outline(result: ParseResult, shown: str) -> str:
    rows: list[str] = []
    for symbol, depth in result.walk():
        rows.append(
            f"{'  ' * depth}{symbol.kind} {symbol.name}"
            f"{collapse(symbol.signature, MAX_OUTLINE_SIGNATURE)}  [{_range(symbol)}]"
        )
    header = f"{shown}（{result.language}，{len(rows)} 个符号）"
    if result.has_errors:
        header += "；注意：文件有语法错误或无法识别的结构，结果可能不完整"
    if not rows:
        return header + "\n（没有识别到符号）"
    if len(rows) > MAX_OUTLINE_LINES:
        omitted = len(rows) - MAX_OUTLINE_LINES
        rows = [*rows[:MAX_OUTLINE_LINES], f"...[还有 {omitted} 个符号未显示]"]
    return header + "\n" + "\n".join(rows)


async def _outline(args: OutlineArgs, context: ToolContext) -> str:
    path = context.resolve_path(args.path)
    shown = _shown(path, context)
    if context.telemetry is not None:
        context.telemetry.add_target_path(shown)
    result = await asyncio.to_thread(_parse, path)
    return spill_output(render_outline(result, shown), context)


def _candidates(matches: list[Symbol], shown: str) -> str:
    rows = [f"  {_range(s):>10}  {s.label()}" for s in matches[:MAX_CANDIDATES]]
    if len(matches) > MAX_CANDIDATES:
        rows.append(f"  ...还有 {len(matches) - MAX_CANDIDATES} 个")
    return (
        f"{shown} 里有 {len(matches)} 个符号匹配，请用更完整的限定名，或传 line 指定其中一个：\n"
        + "\n".join(rows)
    )


async def _read_symbol(args: ReadSymbolArgs, context: ToolContext) -> str:
    path = context.resolve_path(args.path)
    shown = _shown(path, context)
    if context.telemetry is not None:
        context.telemetry.add_target_path(shown)
    result = await asyncio.to_thread(_parse, path)
    matches = find_matches(result, args.name, args.line)
    if not matches:
        where = f"包含第 {args.line} 行的" if args.line is not None else ""
        raise ToolError(
            f"{shown} 里没有找到{where}符号 {args.name!r}；先用 outline 查看文件里有哪些符号。"
        )
    if len(matches) > 1:
        return _candidates(matches, shown)
    symbol = matches[0]
    try:
        text = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(f"读取文件失败：{exc}") from exc
    lines = text.splitlines()
    context.record_file(
        path,
        ranges=[(symbol.start, symbol.end)],
        partial=(symbol.start > 1 or symbol.end < len(lines)),
        text=text,
        total_lines=len(lines),
        source="read_symbol",
    )  # 读过符号也算读过文件：之后可以直接 edit_file
    # 只截到符号末行：完整显示时不出现“继续读取”提示，被字符上限截断时提示的 offset 仍指向原文件行号
    upto = "\n".join(text.splitlines()[: symbol.end])
    body = format_numbered_lines(upto, offset=symbol.start, limit=symbol.end - symbol.start + 1)
    return f"{shown}:{_range(symbol)} {symbol.label()}\n{body}"


def _walk_find_entries(
    base: Path,
    after: tuple[str, ...],
    skip: Callable[[Path], None],
) -> Iterator[tuple[tuple[str, ...], Path, bool]]:
    """按路径分量排序遍历；续页直接略过之前子树，而不是重新读文件。"""
    from xsgent.agent.search_tools import SKIP_DIRS

    def entries(directory: Path) -> Iterator[os.DirEntry[str]]:
        try:
            with os.scandir(directory) as it:
                return iter(sorted(it, key=lambda entry: entry.name))
        except OSError:
            skip(directory)
            return iter(())

    stack: list[tuple[tuple[str, ...], Iterator[os.DirEntry[str]]]] = [((), entries(base))]
    while stack:
        prefix, iterator = stack[-1]
        entry = next(iterator, None)
        if entry is None:
            stack.pop()
            continue
        parts = (*prefix, entry.name)
        path = Path(entry.path)
        try:
            linked = entry.is_symlink() or path.is_junction()
            directory = not linked and entry.is_dir(follow_symlinks=False)
        except OSError:
            skip(path)
            continue
        descend = directory and entry.name not in SKIP_DIRS and not entry.name.startswith(".")
        if parts <= after:
            # 只有游标祖先所在子树中还可能包含游标之后的成员。
            if descend and after[: len(parts)] == parts:
                stack.append((parts, entries(path)))
            continue
        yield parts, path, linked
        if descend:
            stack.append((parts, entries(path)))


def _find_cursor(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    cursor = PurePosixPath(raw)
    if (
        cursor.is_absolute()
        or not cursor.parts
        or any(part in (".", "..") for part in cursor.parts)
    ):
        raise ToolError("无效的 find_symbol cursor，请原样使用 next_cursor")
    return cursor.parts


def _needle(name: str) -> str:
    """用于文本粗筛的关键字：限定名的最后一段，去掉 CSS/HTML 前缀符号。"""
    last = name.replace("::", ".").split(".")[-1] if "::" in name or "." in name[1:] else name
    return last.lstrip("#.@").strip() or name


def _find(
    args: FindSymbolArgs, base: Path, context: ToolContext, stop: threading.Event | None = None
) -> str:
    needle = _needle(args.name).encode()
    extensions = set(supported_extensions(available_only=True))
    hits: list[tuple[int, str, Symbol]] = []
    skipped = 0
    skipped_example = ""
    parsed_with_errors = 0
    visited = candidates = bytes_read = 0
    started = time.monotonic()
    after = _find_cursor(args.cursor)
    last = after
    exhausted_reason: str | None = None

    def skip(file: Path) -> None:
        nonlocal skipped, skipped_example
        skipped += 1
        if not skipped_example:
            skipped_example = _shown(file, context)

    for parts, file, linked in _walk_find_entries(base, after, skip):
        # 在真正读取下一项以前检查工作单元预算。若达到限制，
        # 游标停留在最后已处理路径，下一页不会漏掉当前路径。
        if stop is not None and stop.is_set():
            exhausted_reason = "取消"
            break
        if visited >= MAX_FIND_VISITED:
            exhausted_reason = "访问项数"
            break
        if candidates >= MAX_FIND_FILES:
            exhausted_reason = "候选文件数"
            break
        if time.monotonic() - started >= MAX_FIND_SECONDS:
            exhausted_reason = "处理时间"
            break
        visited += 1
        previous = last
        last = parts
        if file.suffix.lower() not in extensions:
            continue
        if linked:
            skip(file)
            continue
        try:
            info = file.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > MAX_PARSE_BYTES:
                skip(file)
                continue
            remaining = MAX_FIND_READ_BYTES - bytes_read
            if info.st_size > remaining:
                # 文件预算小于一个文件且本页未读任何内容时明确跳过，
                # 避免反复返回相同游标造成无限重试。
                if bytes_read == 0:
                    skip(file)
                    continue
                exhausted_reason = "读取字节数"
                # 当前文件未读取，不能将其标记为已扫描。
                last = previous
                break
            # 单次受限读取后直接解析相同字节，避免候选粗筛与解析
            # 各读一次文件，也避免文件在两次读取之间变化。
            with file.open("rb") as handle:
                data = handle.read(min(MAX_PARSE_BYTES, remaining) + 1)
            bytes_read += len(data)
            if len(data) > MAX_PARSE_BYTES or bytes_read > MAX_FIND_READ_BYTES:
                skip(file)
                continue
        except OSError:
            skip(file)
            continue
        if needle not in data:
            continue
        candidates += 1
        language = language_for(file)
        if language is None:
            continue
        try:
            result = parse_source(language, data)
        except SymbolError:
            skip(file)
            continue
        if result.has_errors:
            parsed_with_errors += 1
        for symbol, _depth in result.walk():
            tier = match_tier(symbol, args.name)
            if tier is not None:
                hits.append((tier, _shown(file, context), symbol))
    lines: list[str] = []
    partial = bool(exhausted_reason or skipped or parsed_with_errors or args.cursor)
    if hits:
        # 本页所有匹配按匹配程度 → 定义优先于声明 → 路径 → 行号排序。
        hits.sort(
            key=lambda item: (item[0], item[2].decl, item[2].secondary, item[1], item[2].start)
        )
        chosen = [(shown, s) for _, shown, s in hits]
        lines = [f"{shown}:{_range(s)}  {s.label()}" for shown, s in chosen[:MAX_FIND_RESULTS]]
        if len(chosen) > MAX_FIND_RESULTS:
            lines.append(f"...[本页共 {len(chosen)} 处，只显示前 {MAX_FIND_RESULTS} 处]")
            partial = True
    elif partial:
        lines = [f"本页已扫描范围内未找到符号 {args.name!r}；不能据此断言整个工作区没有定义。"]
    else:
        lines = [f"没有找到符号 {args.name!r} 的定义（{describe_support()}）。"]
    if skipped:
        lines.append(f"（{skipped} 个文件或目录无法完整扫描，已跳过，例如 {skipped_example}）")
    if parsed_with_errors:
        lines.append(f"（{parsed_with_errors} 个文件有语法错误，结果可能不完整）")
    if partial:
        lines.append(
            f"部分结果：访问 {visited} 项、解析 {candidates} 个候选、读取 {bytes_read} 字节。"
        )
    if exhausted_reason:
        lines.append(f"达到{exhausted_reason}预算。")
        if last and last != after:
            cursor = PurePosixPath(*last).as_posix()
            lines.append(
                f"next_cursor={json.dumps(cursor, ensure_ascii=False)}；"
                "传回相同 name/path 继续扫描（工作区发生变化时建议从头搜索）。"
            )
    return "\n".join(lines)


async def _find_symbol(args: FindSymbolArgs, context: ToolContext) -> str:
    base = context.resolve_path(args.path)
    if not base.is_dir():
        if language_for(base) is None:
            raise ToolError(f"不是目录：{args.path}")
        if context.telemetry is not None:
            context.telemetry.add_target_path(_shown(base, context))
        base = base.parent
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(_find, args, base, context, stop))
    try:
        return spill_output(await asyncio.shield(worker), context)
    except asyncio.CancelledError:
        stop.set()
        # 普通线程 cancellation 只取消等待者；明确请求停止并等待
        # 当前只读工作单元结束，防止已取消的扫描继续消费资源。
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if worker.done() and not worker.cancelled():
            worker.exception()
        raise


def register_symbol_tools(registry: ToolRegistry) -> None:
    support = describe_support()
    registry.register(
        Tool(
            name="outline",
            description=(
                "列出源码文件的符号大纲：类/结构体/命名空间/函数/方法（C/C++、Python），"
                "HTML 的结构元素/带 id 元素/标题/script/style，CSS 的规则与 @media 等，"
                "每项带行号范围（decl 表示只是声明）。看大文件结构、定位函数时先用它，"
                f"比整文件 read_file 省得多。{support}。只读，不需要审批。"
            ),
            args_model=OutlineArgs,
            handler=_outline,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="read_symbol",
            description=(
                "按名字读取一个函数/类/方法/HTML 元素/CSS 规则的完整源码"
                "（带行号，含模板头、装饰器）。"
                "支持限定名（ns::Foo::bar、Foo::bar、Agent._run_round、#app、.btn）；"
                "同名多个（重载、#ifdef 分支）时返回候选列表，再用 line 选一个。"
                "读过的符号所在文件可以直接 edit_file。"
                f"{support}。只读，不需要审批。"
            ),
            args_model=ReadSymbolArgs,
            handler=_read_symbol,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="find_symbol",
            description=(
                "在工作区里按名字查找符号的定义位置（不会匹配注释和字符串），"
                "返回 '路径:行号范围 种类 全名签名'，定义排在声明前面。"
                "部分结果带 next_cursor，可续查。"
                f"不知道函数/类在哪个文件时用它。{support}。只读，不需要审批。"
            ),
            args_model=FindSymbolArgs,
            handler=_find_symbol,
            read_only=True,
        )
    )
