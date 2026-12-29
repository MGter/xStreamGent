"""只读搜索与目录工具：grep（内容搜索）、glob（按文件名模式查找）与 list_dir（列目录）。

都不经过 shell，也不需要沙箱：只读、路径受工作区 fence 约束（danger 模式除外）。
有 ripgrep（``rg``）时用它（尊重 .gitignore，速度快）；没有时退回纯 Python 实现，
跳过常见的依赖/缓存/Windows 用户噪声目录与二进制文件，并在达到上限或超时时及时返回。
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import functools
import os
import re
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from xsgent.agent.result_tools import spill_output
from xsgent.agent.tools import (
    MAX_LINE_CHARS,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    read_process_streams_bounded,
    spawn_options,
    terminate_process_tree,
)

# Python 回退实现里不进入的目录（含常见构建产物与 Windows 用户主目录噪声目录）
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".hypothesis",
        "dist",
        "build",
        "target",
        # Windows 用户目录/系统噪声目录（避免扫描 ~ 时陷入 AppData 等数十万文件）
        "AppData",
        "Application Data",
        "Local Settings",
        "Cookies",
        "NetHood",
        "PrintHood",
        "Recent",
        "SendTo",
        "Start Menu",
        "Templates",
        "$RECYCLE.BIN",
        "System Volume Information",
    }
)
_SKIP_DIRS_LOWER = frozenset(name.casefold() for name in SKIP_DIRS)
MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024  # 回退实现跳过超过 2 MiB 的文件
SEARCH_TIMEOUT_SECONDS = 12.0
GLOB_TIMEOUT_SECONDS = 10.0
LIST_DIR_TIMEOUT_SECONDS = 8.0
MAX_GLOB_RESULTS = 500
DEFAULT_HEAD_LIMIT = 200

OutputMode = Literal["files", "content", "count"]


def _should_skip_dir(name: str) -> bool:
    if name in SKIP_DIRS:
        return True
    return os.name == "nt" and name.casefold() in _SKIP_DIRS_LOWER


class GrepArgs(BaseModel):
    """按正则表达式搜索文件内容。"""

    pattern: str = Field(description="正则表达式（ripgrep / Python re 语法）")
    path: str = Field(
        default=".",
        description="搜索的文件或目录，相对工作目录；默认整个工作区。与 paths 不能同时提供",
    )
    paths: list[str] | None = Field(
        default=None,
        min_length=1,
        description=(
            "可选：一次搜索多个文件或目录（相对工作目录，非空列表），与 path 二选一；"
            "路径按原样解析，不会按空格拆分"
        ),
    )
    glob: str | None = Field(
        default=None, description="只搜索匹配该模式的文件，例如 '*.py' 或 'src/**/*.ts'"
    )
    ignore_case: bool = Field(default=False, description="是否忽略大小写")
    output_mode: OutputMode = Field(
        default="files",
        description="files=只列出匹配的文件；content=列出匹配行（带行号）；count=每个文件的匹配数",
    )
    context: int = Field(default=0, ge=0, le=10, description="content 模式下每个匹配前后附带的行数")
    head_limit: int = Field(
        default=DEFAULT_HEAD_LIMIT, ge=1, le=2000, description="最多返回多少行结果"
    )


class GlobArgs(BaseModel):
    """按文件名模式查找文件。"""

    pattern: str = Field(description="glob 模式，例如 '**/*.py'、'src/*.toml'")
    path: str = Field(default=".", description="从哪个目录开始找，相对工作目录；默认工作区根")


class ListDirArgs(BaseModel):
    """列出目录内容（替代 run_command 里的 ls）。"""

    path: str = Field(default=".", description="目录路径，相对工作目录；默认工作区根")
    depth: int = Field(default=1, ge=1, le=3, description="递归层级（1–3）；默认 1 只列直接子项")
    include_hidden: bool = Field(default=False, description="是否包含以 . 开头的隐藏文件/目录")
    head_limit: int = Field(
        default=DEFAULT_HEAD_LIMIT, ge=1, le=1000, description="最多返回多少条"
    )


def _ripgrep() -> str | None:
    """rg 可执行文件路径；测试里可替换成返回 None 以走 Python 回退。"""
    return shutil.which("rg")


def _relative_arg(path: Path, context: ToolContext) -> str | None:
    """传给 rg 的路径参数：工作区根返回 None（rg 默认搜索 cwd，输出更短）。"""
    if path == context.root:
        return None
    return context.display_path(path).as_posix()


def _limit_lines(lines: list[str], head_limit: int, context: ToolContext) -> str:
    if len(lines) > head_limit:
        lines = [
            *lines[:head_limit],
            "...[还有更多结果未显示；缩小范围或调大 head_limit]",
        ]
    return spill_output("\n".join(lines), context)


async def _run_rg(argv: list[str], cwd: Path) -> tuple[int, str, str]:
    from xsgent.agent.process_environment import build_target_env

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=build_target_env(profile="search").env,
        **spawn_options(),
    )
    try:
        out, err, truncated = await read_process_streams_bounded(
            proc, timeout=SEARCH_TIMEOUT_SECONDS
        )
    except TimeoutError as exc:
        await terminate_process_tree(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        raise ToolError(f"搜索超时（{SEARCH_TIMEOUT_SECONDS:g} 秒），请缩小搜索范围") from exc
    except BaseException:
        await terminate_process_tree(proc)
        with contextlib.suppress(ProcessLookupError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        raise
    if truncated:
        raise ToolError("搜索输出超过上限，请缩小搜索范围。")
    code = proc.returncode if proc.returncode is not None else 2
    return code, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


async def _grep_rg(rg: str, args: GrepArgs, targets: list[Path], context: ToolContext) -> list[str]:
    # --no-require-git：不在 git 仓库里也尊重 .gitignore
    argv = [rg, "--no-config", "--color=never", "--no-heading", "--no-require-git"]
    if args.ignore_case:
        argv.append("-i")
    if args.glob:
        argv += ["--glob", args.glob]
    if args.output_mode == "files":
        argv.append("--files-with-matches")
    elif args.output_mode == "count":
        argv.append("--count")
    else:
        argv += ["--line-number", f"--max-columns={MAX_LINE_CHARS}"]
        if args.context:
            argv += ["-C", str(args.context)]
    argv += ["-e", args.pattern]
    # 单路径且是工作区根时不传路径参数（rg 默认搜 cwd）；其余把全部路径放在 "--" 之后。
    # 只要包含工作区根，根目录已覆盖其余路径（_resolve_targets 会剪枝），同样不传参。
    rels = [_relative_arg(target, context) for target in targets]
    if rels and all(rel is not None for rel in rels):
        argv += ["--", *(rel for rel in rels if rel is not None)]
    code, out, err = await _run_rg(argv, context.root)
    if code == 1:
        return []
    if code != 0:
        raise ToolError(f"搜索失败：{err.strip() or f'rg 退出码 {code}'}")
    lines = out.splitlines()
    if args.output_mode == "files":
        lines.sort()
    return lines


def _iter_files(
    base: Path,
    *,
    deadline: float | None = None,
    timeout_seconds: float | None = None,
) -> Iterator[tuple[str, str]]:
    """遍历目录下的普通文件，跳过 SKIP_DIRS 与隐藏目录；产出（完整路径, 相对 base 的 posix 路径）。

    全程用字符串拼路径：几万个文件逐个建 Path、做 ``relative_to`` 会花掉好几秒。
    base 是文件时相对路径为文件名；提供 ``deadline`` 时超时即抛 ``ToolError``。
    """
    if base.is_file():
        yield str(base), base.name
        return
    top = str(base)
    seen = 0
    timeout_label = f"{timeout_seconds:g}" if timeout_seconds is not None else "限制"
    for dirpath, dirnames, filenames in os.walk(top):
        if deadline is not None and time.monotonic() > deadline:
            raise ToolError(f"搜索超时（{timeout_label} 秒），请缩小搜索范围")
        dirnames[:] = sorted(
            d for d in dirnames if not _should_skip_dir(d) and not d.startswith(".")
        )
        folder = os.path.relpath(dirpath, top).replace(os.sep, "/")
        prefix = "" if folder == "." else folder + "/"
        for name in sorted(filenames):
            seen += 1
            if deadline is not None and (seen & 127) == 0 and time.monotonic() > deadline:
                raise ToolError(f"搜索超时（{timeout_label} 秒），请缩小搜索范围")
            yield os.path.join(dirpath, name), prefix + name


@functools.lru_cache(maxsize=64)
def _path_regex(pattern: str) -> re.Pattern[str]:
    """glob → 正则：* 和 ? 不跨目录，** 可跨任意层目录。"""
    regex = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
    regex = regex.replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    return re.compile(regex)


def _path_match(rel_posix: str, pattern: str) -> bool:
    """按相对路径匹配 glob：* 和 ? 不跨目录，** 可跨任意层目录。"""
    return _path_regex(pattern).fullmatch(rel_posix) is not None


def _glob_match(rel_posix: str, pattern: str) -> bool:
    """rg --glob 语义：不含 / 时只比文件名，含 / 时比相对路径。"""
    if "/" not in pattern:
        return fnmatch.fnmatch(rel_posix.rsplit("/", 1)[-1], pattern)
    return _path_match(rel_posix, pattern)


def _shown_prefix(target: Path, context: ToolContext) -> str:
    """target 下的文件显示时的路径前缀（与 display_path 一致：工作区内相对、工作区外绝对）。"""
    base = target.parent if target.is_file() else target
    shown = context.display_path(base).as_posix()
    return "" if shown == "." else shown + "/"


def _grep_python(
    args: GrepArgs,
    targets: list[Path],
    context: ToolContext,
    *,
    timeout_seconds: float = SEARCH_TIMEOUT_SECONDS,
) -> list[str]:
    try:
        regex = re.compile(args.pattern, re.IGNORECASE if args.ignore_case else 0)
    except re.error as exc:
        raise ToolError(f"正则表达式不合法：{exc}") from exc
    deadline = time.monotonic() + timeout_seconds
    max_results = (
        max(args.head_limit * 2, 400) if args.output_mode == "files" else args.head_limit + 1
    )
    results: list[str] = []
    for target in targets:
        remaining = max_results - len(results)
        if remaining <= 0:
            break
        results.extend(
            _grep_python_target(
                args,
                regex,
                target,
                context,
                deadline=deadline,
                timeout_seconds=timeout_seconds,
                max_results=remaining,
            )
        )
    return results


def _grep_python_target(
    args: GrepArgs,
    regex: re.Pattern[str],
    target: Path,
    context: ToolContext,
    *,
    deadline: float | None = None,
    timeout_seconds: float = SEARCH_TIMEOUT_SECONDS,
    max_results: int | None = None,
) -> list[str]:
    results: list[str] = []
    prefix = _shown_prefix(target, context)
    for file, rel in _iter_files(target, deadline=deadline, timeout_seconds=timeout_seconds):
        if deadline is not None and time.monotonic() > deadline:
            raise ToolError(f"搜索超时（{timeout_seconds:g} 秒），请缩小搜索范围")
        shown = prefix + rel
        if args.glob and not _glob_match(shown, args.glob):
            continue
        try:
            if os.path.getsize(file) > MAX_SCAN_FILE_BYTES:
                continue
            with open(file, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        if b"\0" in data[:8192]:  # 二进制文件
            continue
        lines = data.decode("utf-8", errors="replace").splitlines()
        hits = [index for index, line in enumerate(lines) if regex.search(line)]
        if not hits:
            continue
        if args.output_mode == "files":
            results.append(shown)
        elif args.output_mode == "count":
            results.append(f"{shown}:{len(hits)}")
        else:
            wanted: set[int] = set()
            for index in hits:
                wanted.update(
                    range(max(0, index - args.context), min(len(lines), index + args.context + 1))
                )
            previous = -2
            hit_set = set(hits)
            for index in sorted(wanted):
                if args.context and previous >= 0 and index != previous + 1:
                    results.append("--")
                sep = ":" if index in hit_set else "-"
                results.append(f"{shown}{sep}{index + 1}{sep}{lines[index][:MAX_LINE_CHARS]}")
                previous = index
                if max_results is not None and len(results) >= max_results:
                    return results
        if max_results is not None and len(results) >= max_results:
            return results
    return results


def _resolve_targets(args: GrepArgs, context: ToolContext) -> list[Path]:
    """解析并校验 grep 的搜索路径：处理 path/paths 冲突、逐条检查、去重与目录覆盖剪枝。"""
    if args.paths is not None:
        # path 保持默认 "." 视为未指定；给了非默认 path 再叠加 paths 属于冲突。
        if args.path != ".":
            raise ToolError("path 与 paths 不能同时提供：请只用 paths 指定多个路径，或只用 path")
        raw_paths = args.paths
    else:
        raw_paths = [args.path]
    targets: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_paths:
        target = context.resolve_path(raw)
        if not target.exists():
            raise ToolError(f"路径不存在：{raw}")
        if target in seen:
            continue
        seen.add(target)
        targets.append(target)
    # 已被某个目录目标覆盖的路径不再单独搜索，避免 rg 与 Python 回退重复输出
    covered_dirs = [target for target in targets if target.is_dir()]
    pruned: list[Path] = []
    for target in targets:
        if any(other != target and target.is_relative_to(other) for other in covered_dirs):
            continue
        pruned.append(target)
    return pruned


async def _grep(args: GrepArgs, context: ToolContext) -> str:
    targets = _resolve_targets(args, context)
    for target in targets:
        if target.is_file() and context.telemetry is not None:
            context.telemetry.add_target_path(context.display_path(target).as_posix())
    rg = _ripgrep()
    if rg is not None:
        try:
            lines = await _grep_rg(rg, args, targets, context)
        except FileNotFoundError:
            lines = await asyncio.to_thread(_grep_python, args, targets, context)
    else:
        lines = await asyncio.to_thread(_grep_python, args, targets, context)
    if args.output_mode == "files":
        lines.sort()  # 多路径合并后统一排序，保证 rg 与 Python 回退输出一致
    if not lines:
        return "没有匹配。"
    return _limit_lines(lines, args.head_limit, context)


def _glob_python(
    pattern: str,
    base: Path,
    context: ToolContext,
    *,
    timeout_seconds: float = GLOB_TIMEOUT_SECONDS,
) -> list[Path]:
    del context
    regex = _path_regex(pattern)
    deadline = time.monotonic() + timeout_seconds
    return [
        Path(file)
        for file, rel in _iter_files(base, deadline=deadline, timeout_seconds=timeout_seconds)
        if regex.fullmatch(rel)
    ]


async def _glob(args: GlobArgs, context: ToolContext) -> str:
    base = context.resolve_path(args.path)
    if not base.is_dir():
        raise ToolError(f"不是目录：{args.path}")
    matches = await asyncio.to_thread(_glob_python, args.pattern, base, context)
    if not matches:
        return "没有匹配的文件。"

    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    matches.sort(key=mtime, reverse=True)  # 最近修改的排前面
    lines = [context.display_path(path).as_posix() for path in matches[:MAX_GLOB_RESULTS]]
    if len(matches) > MAX_GLOB_RESULTS:
        lines.append(f"...[共 {len(matches)} 个文件，只显示最近修改的 {MAX_GLOB_RESULTS} 个]")
    return spill_output("\n".join(lines), context)


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}K"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f}M"
    return f"{size / (1024 * 1024 * 1024):.1f}G"


def _list_dir_python(
    base: Path,
    args: ListDirArgs,
    context: ToolContext,
    *,
    timeout_seconds: float = LIST_DIR_TIMEOUT_SECONDS,
) -> list[str]:
    entries: list[str] = []
    deadline = time.monotonic() + timeout_seconds

    def walk(directory: Path, level: int) -> None:
        if time.monotonic() > deadline:
            raise ToolError(f"列目录超时（{timeout_seconds:g} 秒），请缩小范围或降低 depth")
        try:
            children = sorted(
                directory.iterdir(),
                key=lambda item: (not item.is_dir(), item.name.lower()),
            )
        except OSError as exc:
            entries.append(f"{context.display_path(directory).as_posix()}/  [无法读取: {exc}]")
            return
        indent = "  " * (level - 1)
        for child in children:
            if time.monotonic() > deadline:
                raise ToolError(f"列目录超时（{timeout_seconds:g} 秒），请缩小范围或降低 depth")
            name = child.name
            if not args.include_hidden and name.startswith("."):
                continue
            is_dir = child.is_dir()
            skipped = _should_skip_dir(name)
            if is_dir and level > 1 and skipped:
                continue
            if is_dir:
                suffix = " [已跳过]" if skipped and level < args.depth else ""
                entries.append(f"{indent}{name}/{suffix}")
                if level < args.depth and not skipped:
                    walk(child, level + 1)
            else:
                try:
                    size_text = _format_size(child.lstat().st_size)
                except OSError:
                    size_text = "?"
                entries.append(f"{indent}{name}  ({size_text})")
            if len(entries) >= args.head_limit + 1:
                return

    walk(base, 1)
    return entries


async def _list_dir(args: ListDirArgs, context: ToolContext) -> str:
    base = context.resolve_path(args.path)
    if not base.exists():
        raise ToolError(f"路径不存在：{args.path}")
    if not base.is_dir():
        raise ToolError(f"不是目录：{args.path}")
    entries = await asyncio.to_thread(_list_dir_python, base, args, context)
    if not entries:
        return "（空目录）"
    return _limit_lines(entries, args.head_limit, context)


def register_search_tools(registry: ToolRegistry) -> None:
    """把 grep / glob / list_dir 注册进工具表。"""
    registry.register(
        Tool(
            name="grep",
            description=(
                "按正则搜索文件内容（有 ripgrep 时用 rg，尊重 .gitignore）。"
                "output_mode=files 列出文件（默认），"
                "content 列出 '路径:行号:内容'，count 统计次数。"
                "搜索代码时优先用它而不是 run_command 里的 grep/find。只读，不需要审批。"
            ),
            args_model=GrepArgs,
            handler=_grep,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="glob",
            description=(
                "按 glob 模式查找文件（例如 '**/*.py'），按修改时间从新到旧列出相对路径，"
                f"最多 {MAX_GLOB_RESULTS} 个；跳过 .git、node_modules、.venv 等目录。"
                "只读，不需要审批。"
            ),
            args_model=GlobArgs,
            handler=_glob,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="list_dir",
            description=(
                "列出目录内容（目录排前并带 '/'，文件附大小；可选 depth=1..3 递归）。"
                "查看目录结构时优先用它而不是 run_command 里的 ls。只读，不需要审批。"
            ),
            args_model=ListDirArgs,
            handler=_list_dir,
            read_only=True,
        )
    )
