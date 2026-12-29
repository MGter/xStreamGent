"""工作区文件浏览与 Git 读取辅助（TUI 与 Web 共用，不依赖 Textual）。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.winconsole import hidden_window_kwargs

if TYPE_CHECKING:
    from xsgent.remote.client import RemoteWorkspace

RemoteLookup = Callable[[Path], "RemoteWorkspace | None"]

PREVIEW_LIMIT = 1024 * 1024  # 预览读取上限：预览已虚拟化，大文件也不会卡界面
LIST_LIMIT = 32 * 1024 * 1024  # 远端 rg 输出上限：base64 后仍须小于协议单行上限（64 MiB）

CacheKey = tuple[Path, int, int]

DIFF_ARGS = ("diff", "--relative", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")
STATUS_ARGS = ("status", "--porcelain=v2", "--branch", "--untracked-files=no", "-z")
LOG_LIMIT = 200
LOG_ARGS = (
    "log",
    "--graph",
    "--all",
    "--decorate=short",
    "--no-color",
    "-n",
    str(LOG_LIMIT),
    "--format=%x1f%h%x1f%D%x1f%s",
)
SHOW_ARGS = ("show", "--no-color", "--no-ext-diff", "--no-textconv", "--stat", "--patch")


def norm_path(path: Path) -> Path:
    """远程路径只做字面规范化（本机 resolve 会去碰本地同名路径的符号链接）。"""
    return Path(os.path.normpath(path))


def remote_workspace(root: Path) -> RemoteWorkspace | None:
    """root 属于当前的远程工作区（--remote 或 /remote）时返回它：浏览、预览、git 都改在远端执行。"""
    from xsgent.remote.active import workspace_for

    return workspace_for(norm_path(root))


def regular_file(root: Path, path: Path, message: str) -> Path:
    """确认 path 是工作区内的普通文件并返回规范路径；本地看磁盘，远程问宿主。"""
    workspace = remote_workspace(root)
    if workspace is None:
        target = path.resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(message)
        return target
    target = norm_path(path)
    info = workspace.stat(target)
    if info is None:
        raise FileNotFoundError(f"文件不存在：{target}")
    if not target.is_relative_to(root) or not info[2]:
        raise ValueError(message)
    return target


def list_entries(root: Path, folder: Path) -> list[tuple[Path, bool]]:
    """列出工作区内目录的直接子项；非根目录时在首项插入父目录。"""
    workspace = remote_workspace(root)
    if workspace is not None:
        folder = norm_path(folder)
        if not folder.is_relative_to(root):
            raise ValueError("目录超出工作区")
        items = [(folder / name, is_dir) for name, is_dir in workspace.listdir(folder)]
        items.sort(key=lambda item: (not item[1], item[0].name.casefold()))
        if folder != root:
            items.insert(0, (folder.parent, True))
        return items
    if not folder.resolve().is_relative_to(root):
        raise ValueError("目录超出工作区")
    items = [(p, p.is_dir()) for p in folder.iterdir() if not p.is_symlink()]
    items.sort(key=lambda item: (not item[1], item[0].name.casefold()))
    if folder != root:
        items.insert(0, (folder.parent, True))
    return items


def search_terms(query: str) -> tuple[list[str], list[str]]:
    """把搜索框内容拆成（必须包含的词, 排除的词）：空格分隔，`!` 开头为排除，忽略大小写。"""
    include: list[str] = []
    exclude: list[str] = []
    for term in query.casefold().split():
        if term.startswith("!"):
            if term[1:]:
                exclude.append(term[1:])
        else:
            include.append(term)
    return include, exclude


_WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "AppData",
        "Application Data",
        "Local Settings",
        "$RECYCLE.BIN",
        "System Volume Information",
    }
)
_WALK_SKIP_DIRS_LOWER = frozenset(name.casefold() for name in _WALK_SKIP_DIRS)


def _skip_walk_dir(name: str) -> bool:
    if name in _WALK_SKIP_DIRS:
        return True
    return os.name == "nt" and name.casefold() in _WALK_SKIP_DIRS_LOWER


def walk_files(
    root: Path, base: Path, limit: int = 50_000, *, timeout_seconds: float = 10.0
) -> list[str]:
    """没有 rg 时的递归文件列表（相对 base 的 posix 路径）：跳过噪声目录与符号链接，限时返回。"""
    if not base.resolve().is_relative_to(root):
        raise ValueError("目录超出工作区")
    result: list[str] = []
    top = str(base)
    deadline = time.monotonic() + timeout_seconds
    for current, dirs, names in os.walk(top):
        if time.monotonic() > deadline:
            return result
        dirs[:] = sorted(
            d
            for d in dirs
            if not _skip_walk_dir(d) and not os.path.islink(os.path.join(current, d))
        )
        folder = os.path.relpath(current, top).replace(os.sep, "/")
        prefix = "" if folder == "." else folder + "/"
        for name in sorted(names):
            if not os.path.islink(os.path.join(current, name)):
                result.append(prefix + name)
                if len(result) >= limit or (
                    (len(result) & 255) == 0 and time.monotonic() > deadline
                ):
                    return result
    return result


def relative_lines(stdout: bytes, base: Path, sep: str) -> list[str]:
    """rg 输出的路径（以 base 开头）→ 相对 base 的 posix 路径；不在 base 下的丢掉。

    只做字符串切片：几万个文件逐个 ``Path.relative_to`` 要几秒，切片只要几十毫秒。
    """
    prefix = str(base).rstrip(sep) + sep
    size = len(prefix)
    result: list[str] = []
    for raw in stdout.splitlines():
        text = os.fsdecode(raw)
        if text.startswith(prefix) and len(text) > size:
            rel = text[size:]
            result.append(rel.replace(sep, "/") if sep != "/" else rel)
    return result


async def list_files(
    root: Path,
    base: Path,
    *,
    remote_lookup: RemoteLookup | None = None,
) -> list[str]:
    """列出 base 下所有文件（相对 base 的 posix 路径）：优先 rg（可取消、遵循忽略规则），
    没有 rg 时退回 os.walk。"""
    lookup = remote_workspace if remote_lookup is None else remote_lookup
    command = ["rg", "--files", "--hidden", "--glob", "!.git", "--", str(base)]
    workspace = lookup(root)
    if workspace is not None:
        _, stdout = await workspace.exec(command, limit=LIST_LIMIT)
        return relative_lines(stdout, base, "/")
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **hidden_window_kwargs(),
        )
    except FileNotFoundError:
        return await asyncio.to_thread(walk_files, root, base)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
    except (asyncio.CancelledError, TimeoutError):
        process.kill()
        await process.communicate()
        raise
    return relative_lines(stdout, base, os.sep)


async def filter_folder(
    root: Path,
    base: Path,
    query: str,
    *,
    remote_lookup: RemoteLookup | None = None,
) -> list[tuple[Path, str]]:
    """类 Everything 的递归搜索：当前目录下逐层查找（遵循 .gitignore，跳过 .git）。

    空格分隔多个词，须全部出现在相对路径里（AND，逐层收窄）；`!词` 表示排除。
    文件名命中的词越多越靠前，其次层级浅的在前；匹配的目录也会列出。
    全程用相对路径字符串计算，只给最终结果建 Path。
    """
    include, exclude = search_terms(query)
    if not include and not exclude:
        return []
    files = await list_files(root, base, remote_lookup=remote_lookup)
    candidates: dict[str, bool] = {}
    for rel in files:
        candidates.setdefault(rel, False)
        cut = rel.rfind("/")
        while cut > 0:  # 补上各级父目录，遇到已登记的就停
            parent = rel[:cut]
            if parent in candidates:
                break
            candidates[parent] = True
            cut = rel.rfind("/", 0, cut)
    matches: list[tuple[tuple[int, int, str], str, bool]] = []
    for rel, directory in candidates.items():
        relative = rel.casefold()
        if not all(term in relative for term in include):
            continue
        if any(term in relative for term in exclude):
            continue
        name = relative[relative.rfind("/") + 1 :]
        missed = sum(term not in name for term in include)
        matches.append(((missed, relative.count("/") + 1, relative), rel, directory))
    matches.sort(key=lambda item: item[0])
    return [(base / rel, "目录" if directory else "文件名") for _, rel, directory in matches[:200]]


def inside_file(root: Path, rel: str) -> Path | None:
    """本机：root 下的相对路径 → 规范路径；符号链接跳出工作区或不是普通文件时返回 None。"""
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


async def search_text(
    root: Path,
    query: str,
    *,
    remote_lookup: RemoteLookup | None = None,
) -> tuple[list[tuple[Path, str]], str]:
    """用可取消的 rg 进程搜索文件名与内容；返回（结果, 没能完成的原因）。

    先用字符串过滤出命中的相对路径，只对这些候选做 resolve / is_file 检查，
    不再对 rg 列出的每个文件都访问一次磁盘。
    """
    lookup = remote_workspace if remote_lookup is None else remote_lookup
    problem = ""
    results: dict[Path, str] = {}
    commands = [
        ["rg", "--files", "--hidden", "--glob", "!.git", str(root)],
        [
            "rg",
            "-il",
            "--hidden",
            "--glob",
            "!.git",
            "--max-filesize",
            "128K",
            "--",
            query,
            str(root),
        ],
    ]
    try:
        workspace = lookup(root)
        for index, command in enumerate(commands):
            if workspace is not None:
                returncode, stdout = await workspace.exec(command, limit=LIST_LIMIT)
            else:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    **hidden_window_kwargs(),
                )
                try:
                    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
                except (asyncio.CancelledError, TimeoutError):
                    process.kill()
                    await process.communicate()
                    raise
                returncode = process.returncode
            if returncode not in (0, 1, 2):
                continue
            for rel in relative_lines(stdout, root, "/" if workspace is not None else os.sep):
                if index == 0 and query not in rel.casefold():
                    continue
                if workspace is not None:  # rg 只输出文件，远程路径不在本机 resolve
                    path = norm_path(root / rel)
                else:
                    found = inside_file(root, rel)
                    if found is None:
                        continue
                    path = found
                results.setdefault(path, "文件名" if index == 0 else "全文")
                if len(results) >= 200:
                    return list(results.items()), ""
    except OSError as exc:  # 没有 rg、超时、断线：保留已有结果并说明原因
        if isinstance(exc, FileNotFoundError) and lookup(root) is None:
            problem = "找不到 rg（ripgrep），无法全文搜索"
        else:
            problem = str(exc) or "搜索超时，结果可能不完整"
    return sorted(results.items(), key=lambda item: str(item[0]).casefold()), problem


def cache_key(root: Path, path: Path) -> CacheKey:
    """返回预览缓存键：(规范路径, mtime_ns, size)。"""
    workspace = remote_workspace(root)
    if workspace is not None:
        target = norm_path(path)
        info = workspace.stat(target)
        if info is None:
            raise FileNotFoundError(f"文件不存在：{target}")
        if not target.is_relative_to(root) or not info[2]:
            raise ValueError("仅预览工作区内的普通文件")
        return target, info[0], info[1]
    target = path.resolve(strict=True)
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError("仅预览工作区内的普通文件")
    stat = target.stat()
    return target, stat.st_mtime_ns, stat.st_size


async def git_bytes(root: Path, *command: str) -> bytes:
    """在工作区（本地或远程）执行只读 git 命令并返回 stdout 字节。"""
    args = ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", *command]
    workspace = remote_workspace(root)
    if workspace is not None:
        code, data = await workspace.exec(args, limit=PREVIEW_LIMIT + 1, timeout=10)
        if code and len(data) <= PREVIEW_LIMIT:
            raise ValueError("Git 读取失败，请检查当前目录是否属于 Git 仓库")
        return data
    if shutil.which("git") is None:
        raise ValueError("未在 PATH 中找到 git 可执行文件")
    from xsgent.agent.git_state import build_internal_git_env, internal_git_argv

    try:
        safe_args = await asyncio.to_thread(internal_git_argv, root, *command, timeout=10)
        safe_args.insert(1, "--literal-pathspecs")
        process = await asyncio.create_subprocess_exec(
            *safe_args,
            cwd=root,
            env=build_internal_git_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **hidden_window_kwargs(),
        )
    except FileNotFoundError as exc:
        raise ValueError("未在 PATH 中找到 git 可执行文件") from exc
    except subprocess.SubprocessError as exc:
        raise ValueError("Git 配置安全校验失败，读取已拒绝") from exc
    assert process.stdout is not None
    try:
        async with asyncio.timeout(10):
            try:
                return await process.stdout.readexactly(PREVIEW_LIMIT + 1)
            except asyncio.IncompleteReadError as end:
                if await process.wait():
                    raise ValueError("Git 读取失败，请检查当前目录是否属于 Git 仓库") from None
                return end.partial
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def git_changes(root: Path, staged: bool) -> dict[Path, str]:
    """返回暂存区或工作区变更文件映射：{路径: 状态码}。"""
    args = (*DIFF_ARGS, "--cached") if staged else DIFF_ARGS
    raw = await git_bytes(root, *args, "--name-status", "-z", "--", ".")
    fields = raw.split(b"\0")[:-1]
    changes = {
        root / os.fsdecode(name): status.decode("ascii")
        for status, name in zip(fields[::2], fields[1::2], strict=False)
    }
    if not staged:
        others = await git_bytes(
            root, "ls-files", "--others", "--exclude-standard", "-z", "--", "."
        )
        changes.update({root / os.fsdecode(name): "?" for name in others.split(b"\0")[:-1]})
    return changes


def parse_branch(raw: bytes) -> str:
    """把 `git status --porcelain=v2 --branch` 的头部变成 `master@bade6b1 ↑0↓0`。"""
    info: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry.startswith(b"# branch."):
            continue
        key, _, value = entry[len(b"# branch.") :].decode("utf8", "replace").partition(" ")
        info[key] = value
    head = info.get("head", "")
    oid = info.get("oid", "")
    if not head:
        return ""
    label = f"{head}@{'无提交' if oid == '(initial)' else oid[:7]}"
    ahead, _, behind = info.get("ab", "").partition(" ")
    if ahead and behind:
        label += f" ↑{ahead.lstrip('+')}↓{behind.lstrip('-')}"
    return label


def parse_log(raw: bytes) -> list[tuple[str, str | None, str, str]]:
    """解析带 --graph 的 log：返回 (图形前缀, 短 hash 或 None, 引用, 标题)。"""
    rows: list[tuple[str, str | None, str, str]] = []
    for line in raw.decode("utf8", "replace").splitlines():
        graph, sep, rest = line.partition("\x1f")
        if not sep:
            rows.append((line, None, "", ""))
            continue
        sha, _, rest = rest.partition("\x1f")
        refs, _, subject = rest.partition("\x1f")
        rows.append((graph, sha, refs, subject))
    return rows
