"""Workspace browser for the conversation screen."""

import asyncio
import codecs
import contextlib
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult, SuspendNotSupported
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Input, OptionList, Static

from xsgent.app import downloads, git_graph, zmodem
from xsgent.tui.preview import (
    DocumentCache,
    PreviewDocument,
    PreviewView,
    build_document,
    message_document,
    warm,
)

if TYPE_CHECKING:
    from xsgent.remote.client import RemoteWorkspace

_PREVIEW_LIMIT = 1024 * 1024  # 预览读取上限：预览已虚拟化，大文件也不会卡界面
_LIST_LIMIT = 32 * 1024 * 1024  # 远端 rg 输出上限：base64 后仍须小于协议单行上限（64 MiB）
_PREFETCH_DELAY = 0.12  # 光标停稳多久后预读（防抖，快速滚动列表时不做无用功）


def _remote(root: Path) -> "RemoteWorkspace | None":
    """root 属于当前的远程工作区（--remote 或 /remote）时返回它：浏览、预览、git 都改在远端执行。"""
    from xsgent.remote.active import workspace_for

    return workspace_for(_norm(root))


def _norm(path: Path) -> Path:
    """远程路径只做字面规范化（本机 resolve 会去碰本地同名路径的符号链接）。"""
    return Path(os.path.normpath(path))


def _regular_file(root: Path, path: Path, message: str) -> Path:
    """确认 path 是工作区内的普通文件并返回规范路径；本地看磁盘，远程问宿主。"""
    workspace = _remote(root)
    if workspace is None:
        target = path.resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(message)
        return target
    target = _norm(path)
    info = workspace.stat(target)
    if info is None:
        raise FileNotFoundError(f"文件不存在：{target}")
    if not target.is_relative_to(root) or not info[2]:
        raise ValueError(message)
    return target


def _entries(root: Path, folder: Path) -> list[tuple[Path, bool]]:
    workspace = _remote(root)
    if workspace is not None:
        folder = _norm(folder)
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


def send_to_terminal(app: Any, root: Path, text: str) -> zmodem.TransferResult:
    """把工作区里的文件或目录经 ZMODEM（sz）发到本机：目录先打成 zip，远端文件先取回来。

    界面先让出终端；路径不能下载时抛 ``downloads.DownloadError``。
    """
    item = downloads.plan(root, text)
    with downloads.materialize(root, item) as path, app.suspend():
        return zmodem.send(path)


def _search_terms(query: str) -> tuple[list[str], list[str]]:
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


def _editor_command() -> list[str] | None:
    """外部编辑器命令：$VISUAL → $EDITOR → vim → vi；找不到可执行文件返回 None。"""
    for candidate in (os.environ.get("VISUAL"), os.environ.get("EDITOR"), "vim", "vi"):
        if not candidate:
            continue
        try:
            command = shlex.split(candidate)
        except ValueError:
            continue
        if command and shutil.which(command[0]):
            return command
    return None


def _walk_files(root: Path, base: Path, limit: int = 50_000) -> list[str]:
    """没有 rg 时的递归文件列表（相对 base 的 posix 路径）：跳过 .git 和符号链接，最多 limit 个。"""
    if not base.resolve().is_relative_to(root):
        raise ValueError("目录超出工作区")
    result: list[str] = []
    top = str(base)
    for current, dirs, names in os.walk(top):
        dirs[:] = sorted(
            d for d in dirs if d != ".git" and not os.path.islink(os.path.join(current, d))
        )
        folder = os.path.relpath(current, top).replace(os.sep, "/")
        prefix = "" if folder == "." else folder + "/"
        for name in sorted(names):
            if not os.path.islink(os.path.join(current, name)):
                result.append(prefix + name)
                if len(result) >= limit:
                    return result
    return result


def _relative_lines(stdout: bytes, base: Path, sep: str) -> list[str]:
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


async def filter_folder(root: Path, base: Path, query: str) -> list[tuple[Path, str]]:
    """类 Everything 的递归搜索：当前目录下逐层查找（遵循 .gitignore，跳过 .git）。

    空格分隔多个词，须全部出现在相对路径里（AND，逐层收窄）；`!词` 表示排除。
    文件名命中的词越多越靠前，其次层级浅的在前；匹配的目录也会列出。
    全程用相对路径字符串计算，只给最终结果建 Path。
    """
    include, exclude = _search_terms(query)
    if not include and not exclude:
        return []
    files = await _list_files(root, base)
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


async def _list_files(root: Path, base: Path) -> list[str]:
    """列出 base 下所有文件（相对 base 的 posix 路径）：优先 rg（可取消、遵循忽略规则），
    没有 rg 时退回 os.walk。"""
    command = ["rg", "--files", "--hidden", "--glob", "!.git", "--", str(base)]
    workspace = _remote(root)
    if workspace is not None:
        _, stdout = await workspace.exec(command, limit=_LIST_LIMIT)
        return _relative_lines(stdout, base, "/")
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except FileNotFoundError:
        return await asyncio.to_thread(_walk_files, root, base)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
    except (asyncio.CancelledError, TimeoutError):
        process.kill()
        await process.communicate()
        raise
    return _relative_lines(stdout, base, os.sep)


def _inside_file(root: Path, rel: str) -> Path | None:
    """本机：root 下的相对路径 → 规范路径；符号链接跳出工作区或不是普通文件时返回 None。"""
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


async def search_text(root: Path, query: str) -> tuple[list[tuple[Path, str]], str]:
    """用可取消的 rg 进程搜索文件名与内容；返回（结果, 没能完成的原因）。

    先用字符串过滤出命中的相对路径，只对这些候选做 resolve / is_file 检查，
    不再对 rg 列出的每个文件都访问一次磁盘。
    """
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
        workspace = _remote(root)
        for index, command in enumerate(commands):
            if workspace is not None:
                returncode, stdout = await workspace.exec(command, limit=_LIST_LIMIT)
            else:
                process = await asyncio.create_subprocess_exec(
                    *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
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
            for rel in _relative_lines(stdout, root, "/" if workspace is not None else os.sep):
                if index == 0 and query not in rel.casefold():
                    continue
                if workspace is not None:  # rg 只输出文件，远程路径不在本机 resolve
                    path = _norm(root / rel)
                else:
                    found = _inside_file(root, rel)
                    if found is None:
                        continue
                    path = found
                results.setdefault(path, "文件名" if index == 0 else "全文")
                if len(results) >= 200:
                    return list(results.items()), ""
    except OSError as exc:  # 没有 rg、超时、断线：保留已有结果并说明原因
        if isinstance(exc, FileNotFoundError) and _remote(root) is None:
            problem = "找不到 rg（ripgrep），无法全文搜索"
        else:
            problem = str(exc) or "搜索超时，结果可能不完整"
    return sorted(results.items(), key=lambda item: str(item[0]).casefold()), problem


_CacheKey = tuple[Path, int, int]


def _cache_key(root: Path, path: Path) -> _CacheKey:
    workspace = _remote(root)
    if workspace is not None:
        target = _norm(path)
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


def _load_file(root: Path, key: _CacheKey) -> PreviewDocument:
    """后台线程：读文件、切行，并预先高亮第一屏（打开时不会先闪一下纯文本）。"""
    target = key[0]
    if not target.is_relative_to(root):
        raise ValueError("仅预览工作区内的普通文件")
    workspace = _remote(root)
    if workspace is not None:
        return _document(workspace.read_bytes(target, _PREVIEW_LIMIT + 1), target)
    with target.open("rb") as stream:
        data = stream.read(_PREVIEW_LIMIT + 1)
    return _document(data, target)


async def _git(root: Path, *command: str) -> bytes:
    args = ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", *command]
    workspace = _remote(root)
    if workspace is not None:
        code, data = await workspace.exec(args, limit=_PREVIEW_LIMIT + 1, timeout=10)
        if code and len(data) <= _PREVIEW_LIMIT:
            raise ValueError("Git 读取失败，请检查当前目录是否属于 Git 仓库")
        return data
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=root,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdout is not None
    try:
        async with asyncio.timeout(10):
            try:
                return await process.stdout.readexactly(_PREVIEW_LIMIT + 1)
            except asyncio.IncompleteReadError as end:
                if await process.wait():
                    raise ValueError("Git 读取失败，请检查当前目录是否属于 Git 仓库") from None
                return end.partial
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


def _document(data: bytes, path: Path | None) -> PreviewDocument:
    """把读到的字节变成预览文档；path 为 None 表示 git diff 输出。"""
    truncated = len(data) > _PREVIEW_LIMIT
    if b"\0" in data:
        return message_document("二进制文件，无法预览")
    try:
        content = codecs.getincrementaldecoder("utf8")(
            errors="strict" if path else "replace"
        ).decode(data[:_PREVIEW_LIMIT], final=not truncated)
    except UnicodeDecodeError:
        return message_document("无法按 UTF-8 解码")
    if not content:
        return message_document("空文件" if path else "没有变更")
    if path is None:
        kind = "diff"
    elif path.suffix.lower() in (".md", ".markdown"):
        kind = "markdown"
    else:
        kind = "code"
    doc = build_document(content, path, kind=kind)
    doc.truncated = truncated
    warm(doc)
    return doc


_DIFF = ("diff", "--relative", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")


async def _changes(root: Path, staged: bool) -> dict[Path, str]:
    args = (*_DIFF, "--cached") if staged else _DIFF
    raw = await _git(root, *args, "--name-status", "-z", "--", ".")
    fields = raw.split(b"\0")[:-1]
    changes = {
        root / os.fsdecode(name): status.decode("ascii")
        for status, name in zip(fields[::2], fields[1::2], strict=False)
    }
    if not staged:
        others = await _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
        changes.update({root / os.fsdecode(name): "?" for name in others.split(b"\0")[:-1]})
    return changes


_STATUS = ("status", "--porcelain=v2", "--branch", "--untracked-files=no", "-z")
_LOG_LIMIT = 200
_LOG = (
    "log",
    "--graph",
    "--all",
    "--decorate=short",
    "--no-color",
    "-n",
    str(_LOG_LIMIT),
    "--format=%x1f%h%x1f%D%x1f%s",
)
_SHOW = ("show", "--no-color", "--no-ext-diff", "--no-textconv", "--stat", "--patch")


def _parse_branch(raw: bytes) -> str:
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


def _parse_log(raw: bytes) -> list[tuple[str, str | None, str, str]]:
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


_LANE_COLORS = (
    "#66a3ff",
    "#72c48c",
    "#e0b05c",
    "#bc9ef0",
    "#f08078",
    "#56d4dd",
    "#f29e74",
    "#a3be8c",
)
_REF_STYLES = {
    "head": "bold #3fb950",
    "branch": "bold #6cb6ff",
    "remote": "#bc9ef0",
    "tag": "bold #d29922",
    "stash": "#f29e74",
    "checkpoint": "dim #8b92a0",
    "other": "dim",
}


def _graph_row_label(row: git_graph.GraphRow, *, pad_lanes: int) -> Text:
    label = Text()
    for chunk, color_idx in git_graph.render_unicode_graph(row, pad_lanes=pad_lanes):
        style = _LANE_COLORS[color_idx % len(_LANE_COLORS)] if color_idx >= 0 else ""
        label.append(chunk, style=style)
    label.append(row.sha, style="#d29922")
    rel = git_graph.format_relative_time(row.timestamp)
    if rel:
        label.append(f" {rel:>5}", style="dim")
    for ref in row.refs:
        style = _REF_STYLES.get(ref.kind, "dim")
        text = f"HEAD→{ref.name}" if ref.kind == "head" and ref.name != "HEAD" else ref.name
        label.append(f" [{text}]", style=style)
    label.append(f" {row.subject}")
    return label


def _log_label(graph: str, sha: str | None, refs: str, subject: str) -> Text:
    label = Text(graph, style="magenta")
    if sha is None:
        return label
    label.append(sha, style="#d29922")
    if refs:
        label.append(f" ({refs})", style="bold #3fb950")
    label.append(f" {subject}")
    return label


_STATUS_COLORS = {"D": "#f85149", "M": "#d29922", "A": "#3fb950", "?": "#6cb6ff"}


class _EntryList(OptionList):
    """目录列表：单击只移动光标，双击才进入目录/打开文件（键盘 Enter 不受影响）。"""

    async def _on_click(self, event: events.Click) -> None:
        if event.chain < 2:
            event.prevent_default()
            index = event.style.meta.get("option")
            if index is not None and not self.get_option_at_index(index).disabled:
                self.highlighted = index


class Explorer(Vertical):
    DEFAULT_CSS = """
    Explorer { display: none; width: 1fr; height: 1fr; border: round $panel;
        border-title-color: $text-muted; border-subtitle-color: $text-muted; }
    Explorer:focus-within { border: round $primary; }
    Explorer > OptionList {
        height: 1fr; border: none; padding: 0; background: $background;
        scrollbar-size-vertical: 1;
    }
    /* 默认样式聚焦时会加边框，让列表往下跳一行 */
    Explorer > OptionList:focus { border: none; }
    Explorer > #file-preview { display: none; height: 1fr; padding: 0 1; }
    Explorer > #transfer-bar {
        display: none; height: 1; background: $surface; align: right middle;
    }
    .transfer-button {
        width: auto; height: 1; padding: 0 1; color: $primary; text-style: bold;
    }
    .transfer-button:hover { background: $boost; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "back", "返回"),
        ("left,backspace", "parent", "上级目录"),
        ("right,enter", "open_selected", "进入目录/打开文件"),
        ("slash", "find", "递归搜索当前目录"),
        ("ctrl+shift+f", "full_text_search", "全文搜索"),
        ("h", "parent", "上级目录"),
        ("l", "open_selected", "进入目录/打开文件"),
        ("j", "cursor_down", "下一项"),
        ("k", "cursor_up", "上一项"),
        ("ctrl+u", "page_up", "上翻半页"),
        ("ctrl+d", "page_down", "下翻半页"),
        ("ctrl+b", "page_up", "上翻一页"),
        ("ctrl+f", "page_down", "下翻一页"),
        ("g", "top", "顶部"),
        ("shift+g", "bottom", "底部"),
        ("q", "close_panel", "关闭面板"),
        ("r", "reload", "刷新"),
        ("s", "stage_view", "暂存区"),
        ("L,shift+l", "history", "提交历史"),
        ("f", "history_scope", "切换历史范围"),
        ("v", "edit", "用 $EDITOR 编辑"),
    ]

    def __init__(self, root: Path, *, git: bool = False) -> None:
        super().__init__(id="git" if git else "files")
        self.root = self.folder = root.resolve()
        self.git, self.staged = git, False
        self.items: list[tuple[Path, bool]] = []
        self.changes: dict[Path, str] = {}
        self.selection: dict[Path, int] = {}
        self.options = _EntryList()
        self.preview = PreviewView(id="file-preview")
        self._cache = DocumentCache()
        self._prefetch_timer: Timer | None = None
        self.mode = "list"
        self.view_path: Path | None = None
        self.view_diff = False
        self.view_staged = False
        self.view_commit: str | None = None
        self.branch = ""
        self.history = False
        self.history_scope: git_graph.GitLogScope = "clean"
        self.history_limit = git_graph.DEFAULT_LOG_LIMIT
        self.history_has_more = False
        self.commits: list[str | None] = []
        self.history_index = 0

    def compose(self) -> ComposeResult:
        yield self.options
        yield self.preview
        with Horizontal(id="transfer-bar"):
            yield Static(" [↑ 上传] ", markup=False, id="upload-button", classes="transfer-button")
            yield Static(
                " [↓ 下载] ", markup=False, id="download-button", classes="transfer-button"
            )

    def on_mount(self) -> None:
        self._update_transfer_bar()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self.mode == "preview":
            return action in (
                "back",
                "parent",
                "reload",
                "edit",
                "close_panel",
                "cursor_down",
                "cursor_up",
                "page_down",
                "page_up",
                "top",
                "bottom",
            )
        if action == "history_scope":
            return self.git and self.history
        return True

    def _key(self, action_id: str, fallback: str) -> str:
        """当前键位的显示名（键位可在设置里修改）；脱离 XsgentApp 使用时退回默认。"""
        label = getattr(self.app, "key_label", None)
        return str(label(action_id)) if callable(label) else fallback

    def refresh_header(self) -> None:
        self._update_header()

    def _update_header(self) -> None:
        files = f"{self._key('panel.files', 'Alt+E')} 目录"
        git = f"{self._key('panel.git', 'Alt+G')} Git"
        branch = f"{self.branch} · " if self.branch else ""
        if self.mode == "preview" and self.view_commit is not None:
            self.border_title = Text(f"{git} · {branch}提交 {self.view_commit}")
            self.border_subtitle = "r 刷新 · Esc 返回"
        elif self.mode == "preview" and self.view_path is not None:
            prefix = f"{git} · " if self.view_diff else f"{files} · "
            self.border_title = Text(f"{prefix}{self.view_path.relative_to(self.root)}")
            self.border_subtitle = (
                "r 刷新 · Esc 返回" if self.view_diff else "v 编辑 · r 刷新 · Esc 返回"
            )
        elif self.git and self.history:
            scope_text = git_graph.scope_label(self.history_scope)
            self.border_title = Text(f"{git} · {branch}提交历史（{scope_text}）")
            self.border_subtitle = "Enter 查看 · f 切换范围 · L/Esc 返回 · r 刷新"
        else:
            title = (
                f"{git} · {branch}" + ("已暂存" if self.staged else "未暂存") if self.git else files
            )
            self.border_title = Text(f"{title}  {self.folder.relative_to(self.root)}")
            self.border_subtitle = (
                "s 切换 · L 历史 · r 刷新" if self.git else "Enter 打开 · v 编辑 · r 刷新"
            )

    @work(exclusive=True)
    async def action_reload(self) -> None:
        if self.mode == "preview" and self.view_commit is not None:
            await self._load_commit(self.view_commit)
            return
        if self.mode == "preview" and self.view_path is not None:
            await self._load_preview(self.view_path, self.view_diff, self.view_staged)
            return
        if self.mode != "list":
            return
        if self.options.highlighted is not None:
            if self.history:
                self.history_index = self.options.highlighted
            else:
                self.selection[self.folder] = self.options.highlighted
        self.options.clear_options()
        self._update_header()
        if self.git:
            await self._load_branch()
            if self.mode != "list":
                return
        if self.git and self.history:
            await self._load_history()
            return
        try:
            if self.git:
                self.changes = await _changes(self.root, self.staged)
                if self.mode != "list":
                    return
                children = set()
                for path in self.changes:
                    if path.is_relative_to(self.folder) and path != self.folder:
                        parts = path.relative_to(self.folder).parts
                        children.add((self.folder / parts[0], len(parts) > 1))
                self.items = sorted(
                    children, key=lambda pair: (not pair[1], pair[0].name.casefold())
                )
                if self.folder != self.root:
                    self.items.insert(0, (self.folder.parent, True))
            else:
                self.items = await asyncio.to_thread(_entries, self.root, self.folder)
                if self.mode != "list":
                    return
            for path, directory in self.items:
                name = (
                    "../" if path == self.folder.parent else path.name + ("/" if directory else "")
                )
                status = self.changes.get(path, "")
                label = Text(
                    f"{status} " if status else "",
                    style=_STATUS_COLORS.get(status, ""),
                )
                label.append(name, style="bold #6cb6ff" if directory else "")
                self.options.add_option(label)
            if self.items:
                self.options.highlighted = min(
                    self.selection.get(self.folder, 0), len(self.items) - 1
                )
            else:
                self.border_subtitle = "无变更 · s 切换" if self.git else "空目录"
        except (OSError, ValueError, RuntimeError) as exc:
            self.border_subtitle = Text(str(exc) or "读取超时")
        if self.mode == "list":
            self._update_transfer_bar()

    async def _load_branch(self) -> None:
        """读当前分支、HEAD 短 hash 与相对上游的领先/落后数，显示在面板标题里。"""
        try:
            self.branch = _parse_branch(await _git(self.root, *_STATUS))
        except (OSError, ValueError, RuntimeError):
            self.branch = ""
        self._update_header()

    async def _load_history(self) -> None:
        self.items = []
        self.commits = []
        self.history_has_more = False
        try:
            args = git_graph.log_command(scope=self.history_scope, limit=self.history_limit)
            raw = await _git(self.root, *args)
        except (OSError, ValueError, RuntimeError) as exc:
            if self.mode == "list" and self.history:
                self.border_subtitle = Text(
                    "暂无提交" if "无提交" in self.branch else (str(exc) or "读取超时")
                )
            return
        if self.mode != "list" or not self.history:
            return
        page = git_graph.build_log_page(
            raw,
            scope=self.history_scope,
            limit=self.history_limit,
        )
        self.history_has_more = page.has_more
        pad_lanes = min(page.max_width, 8)
        for row in page.rows:
            self.commits.append(row.sha)
            self.options.add_option(_graph_row_label(row, pad_lanes=pad_lanes))
        if page.has_more and self.history_limit < git_graph.MAX_LOG_LIMIT:
            self.commits.append(None)
            self.options.add_option(Text("  … 加载更多提交（Enter）", style="dim #6cb6ff"))
        if self.commits:
            self.options.highlighted = min(self.history_index, len(self.commits) - 1)
        else:
            self.border_subtitle = "暂无提交 · f 切换范围 · L 返回"

    async def _load_commit(self, sha: str) -> None:
        try:
            data = await _git(self.root, *_SHOW, sha)
            doc = await asyncio.to_thread(_document, data, None)
            if self.mode != "preview" or self.view_commit != sha:
                return
            self.preview.show(doc)
            if doc.truncated:
                self.border_title = Text(f"已截断 · 提交 {sha}")
        except (OSError, ValueError, RuntimeError) as exc:
            if self.mode == "preview" and self.view_commit == sha:
                self.preview.show_message(str(exc) or "读取超时")

    async def _load_preview(self, path: Path, diff: bool, staged: bool) -> None:
        try:
            if diff:
                args = (*_DIFF, "--cached") if staged else _DIFF
                data = await _git(self.root, *args, "--", str(path.relative_to(self.root)))
                doc = await asyncio.to_thread(_document, data, None)
            else:
                doc = await self._file_document(path)
            if self.mode != "preview" or self.view_path != path:
                return
            self.preview.show(doc)
            if doc.truncated:
                self.border_title = Text(f"已截断 · {path.name}")
        except (OSError, ValueError, RuntimeError) as exc:
            if self.mode == "preview" and self.view_path == path:
                self.preview.show_message(str(exc) or "读取超时")

    async def _file_document(self, path: Path) -> PreviewDocument:
        """按 (路径, mtime, 大小) 命中缓存就直接复用，否则后台读取并放进缓存。"""
        key = await asyncio.to_thread(_cache_key, self.root, path)
        doc = self._cache.get(key)
        if doc is None:
            doc = await asyncio.to_thread(_load_file, self.root, key)
            self._cache.put(key, doc)
        return doc

    @work(exclusive=True, group="prefetch")
    async def _prefetch(self) -> None:
        """光标停在文件上时预读并预高亮第一屏，按 Enter 时直接显示（yazi 的 preload）。"""
        path = self._selected_file()
        if path is None or self.mode != "list":
            return
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            await self._file_document(path)

    def _open_preview(self, path: Path, *, diff: bool, staged: bool) -> None:
        try:
            target = _regular_file(self.root, path, "仅预览工作区内的普通文件")
        except (OSError, ValueError) as exc:
            self.notify(str(exc), severity="error")
            return
        self.view_path = target
        self.view_commit = None
        self.view_diff = diff
        self.view_staged = staged
        self._enter_preview()

    def _open_commit(self, sha: str) -> None:
        self.view_path = None
        self.view_commit = sha
        self.view_diff = True
        self._enter_preview()

    def _enter_preview(self) -> None:
        self.mode = "preview"
        self.options.display = False
        with contextlib.suppress(NoMatches):
            self.query_one("#transfer-bar", Horizontal).display = False
        self.preview.display = True
        self.preview.show_message("读取中…")
        self._update_header()
        self.preview.focus()
        self.action_reload()

    def _show_list(self) -> None:
        self.mode = "list"
        self.view_path = None
        self.view_commit = None
        self.preview.display = False
        self.options.display = True
        self._update_header()
        self.options.focus()
        self.action_reload()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._open_selected(event.option_index)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._update_transfer_bar()
        if self._prefetch_timer is not None:
            self._prefetch_timer.stop()
        if not self.git:
            self._prefetch_timer = self.set_timer(_PREFETCH_DELAY, self._prefetch)

    def _selected_file(self) -> Path | None:
        if self.git or self.options.highlighted is None:
            return None
        index = self.options.highlighted
        if index >= len(self.items):
            return None
        path, directory = self.items[index]
        if _remote(self.root) is not None:
            # 列表来自远端 listdir，已经区分了目录；不为每次光标移动再问一次远端
            target = _norm(path)
            return None if directory or not target.is_relative_to(self.root) else target
        if directory or not path.is_file():
            return None
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return None
        return resolved if resolved.is_relative_to(self.root) else None

    def _selected_download(self) -> Path | None:
        """光标所在的可以下载的东西：文件，或目录（打成 zip）；“..” 不算。"""
        file = self._selected_file()
        if file is not None:
            return file
        index = self.options.highlighted
        if self.git or self.history or index is None or index >= len(self.items):
            return None
        path, directory = self.items[index]
        return path if directory and path != self.folder.parent else None

    def _update_transfer_bar(self) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#transfer-bar", Horizontal).display = (
                self.mode == "list" and self._selected_download() is not None
            )

    @on(events.Click, ".transfer-button")
    def _transfer_clicked(self, event: events.Click) -> None:
        event.stop()
        if event.widget is not None and event.widget.id == "upload-button":
            self.action_upload()
        else:
            self.action_download()

    def action_upload(self) -> None:
        """经 ZMODEM（rz）把本机的文件收进当前目录；终端不支持时会超时取消。"""
        if self.git or self.mode != "list":
            return
        if _remote(self.root) is not None:
            # rz 跑在本机：目录是远端路径，本机碰巧有同名目录时会传错地方
            self.notify("远程工作区暂不支持上传", severity="warning")
            return
        if getattr(self.app, "any_task_running", False):
            self.notify("任务结束后再传输文件")
            return
        try:
            with self.app.suspend():
                result = zmodem.receive(self.folder)
        except (OSError, SuspendNotSupported) as exc:
            self.notify(f"上传失败：{exc}", severity="error")
            return
        self._report(result)
        self.action_reload()

    def action_download(self) -> None:
        """经 ZMODEM 把光标所在的文件发到本机；目录先打成 zip。终端不支持时会超时取消。"""
        if self.mode != "list":
            return
        path = self._selected_download()
        if path is None:
            return
        if getattr(self.app, "any_task_running", False):
            self.notify("任务结束后再传输文件")
            return
        try:
            result = send_to_terminal(self.app, self.root, str(path))
        except (ValueError, OSError, SuspendNotSupported) as exc:
            self.notify(f"下载失败：{exc}", severity="error")
            return
        self._report(result)
        self.action_reload()

    def _report(self, result: zmodem.TransferResult) -> None:
        self.notify(result.message, severity="information" if result.ok else "warning")

    def _count(self) -> int:
        return len(self.commits) if self.history else len(self.items)

    def action_open_selected(self) -> None:
        if self.options.highlighted is None or not self._count():
            return
        self._open_selected(self.options.highlighted)

    def _open_selected(self, index: int) -> None:
        if self.history:
            sha = self.commits[index] if index < len(self.commits) else None
            if sha:
                self._open_commit(sha)
            elif self.history_has_more and self.history_limit < git_graph.MAX_LOG_LIMIT:
                self.history_index = index
                self.history_limit = min(self.history_limit + 100, git_graph.MAX_LOG_LIMIT)
                self.action_reload()
            return
        path, directory = self.items[index]
        if directory:
            self._navigate(path)
        else:
            diff = self.git and self.changes.get(path) != "?"
            self._open_preview(path, diff=diff, staged=self.staged)

    def action_cursor_down(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_down(animate=False)
        else:
            self.options.action_cursor_down()

    def action_cursor_up(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_up(animate=False)
        else:
            self.options.action_cursor_up()

    def action_page_down(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_page_down(animate=False)
        else:
            self.options.action_page_down()

    def action_page_up(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_page_up(animate=False)
        else:
            self.options.action_page_up()

    def action_top(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_home(animate=False)
        elif self._count():
            self.options.highlighted = 0

    def action_bottom(self) -> None:
        if self.mode == "preview":
            self.preview.scroll_end(animate=False)
        elif self._count():
            self.options.highlighted = self._count() - 1

    def action_close_panel(self) -> None:
        cast(Any, self.app).action_explore("git" if self.git else "files")

    def action_find(self) -> None:
        if not self.git:
            self.app.push_screen(FileSearch(self.root, self, full_text=False))

    def action_full_text_search(self) -> None:
        if not self.git:
            self.app.push_screen(FileSearch(self.root, self, full_text=True))

    def _after_read(self, _: None) -> None:
        for panel in self.app.query(Explorer):
            if panel.display and panel.git:
                panel.action_reload()

    def action_edit(self) -> None:
        """用外部编辑器（$VISUAL / $EDITOR，默认 vim）打开预览中或列表里选中的文件。"""
        if self.mode == "preview" and not self.view_diff:
            path = self.view_path
        elif self.mode == "list" and not self.git:
            path = self._selected_file()
        else:
            return
        if path is None:
            return
        try:
            target = _regular_file(self.root, path, "只能编辑工作区内的普通文件")
        except (OSError, ValueError) as exc:
            self.notify(f"无法编辑：{exc}", severity="error")
            return
        if getattr(self.app, "any_task_running", False):
            self.notify("任务结束后再编辑文件")
            return
        workspace = _remote(self.root)
        if workspace is not None:
            try:
                with self.app.suspend():  # 在远端用它的 $EDITOR 打开（ssh -t）
                    subprocess.run(
                        workspace.editor_argv(target), env=workspace.ssh_env(), check=False
                    )
            except (OSError, SuspendNotSupported) as exc:
                self.notify(f"打开远端编辑器失败：{exc}", severity="error")
                return
            self.action_reload()
            self._after_read(None)
            return
        command = _editor_command()
        if command is None:
            self.notify("找不到编辑器：请设置 $EDITOR 或安装 vim", severity="error")
            return
        try:
            with self.app.suspend():
                subprocess.run([*command, str(target)], cwd=target.parent, check=False)
        except (OSError, SuspendNotSupported) as exc:
            self.notify(f"打开编辑器失败：{exc}", severity="error")
            return
        self.action_reload()  # 预览缓存按 mtime/大小失效，改过的内容会重新读取
        self._after_read(None)  # 同步刷新 Git 面板

    def _navigate(self, folder: Path) -> None:
        self.selection[self.folder] = self.options.highlighted or 0
        self.options.clear_options()
        self.folder = folder
        self.action_reload()

    def action_stage_view(self) -> None:
        if not self.git or self.mode != "list":
            return
        if self.history:
            self._leave_history()
        else:
            self.staged = not self.staged
            self._navigate(self.root)

    def action_history(self) -> None:
        """在 Git 面板里切换“变更文件”与“提交历史”。"""
        if not self.git or self.mode != "list":
            return
        if self.history:
            self._leave_history()
            return
        if self.options.highlighted is not None:
            self.selection[self.folder] = self.options.highlighted
        self.history = True
        self.options.clear_options()
        self.action_reload()

    def action_history_scope(self) -> None:
        """在提交历史里循环切换范围：业务分支 → 当前分支 → 全部（含快照）。"""
        if not (self.git and self.history and self.mode == "list"):
            return
        self.history_scope = git_graph.next_scope(self.history_scope)
        self.history_index = 0
        self.history_limit = git_graph.DEFAULT_LOG_LIMIT
        self.options.clear_options()
        self.action_reload()

    def _leave_history(self) -> None:
        if self.options.highlighted is not None:
            self.history_index = self.options.highlighted
        self.history = False
        self.commits = []
        self.options.clear_options()
        self.action_reload()

    def action_parent(self) -> None:
        """← / h / Backspace：返回上一层；已在工作区根目录时不动（不离开面板）。"""
        if self.mode == "list" and not self.history and self.folder == self.root:
            return
        self.action_back()

    def action_back(self) -> None:
        if self.mode == "preview":
            self._show_list()
            return
        if self.history:
            self._leave_history()
        elif self.folder == self.root:
            self.app.query_one("#prompt").focus()
        else:
            self._navigate(self.folder.parent)


class FileSearch(ModalScreen[None]):
    DEFAULT_CSS = """
    FileSearch { align: center middle; }
    FileSearch.floating { background: transparent; }
    FileSearch > Vertical { width: 72; max-width: 94%; height: 24; border: round $primary;
        background: $surface; padding: 1; }
    FileSearch OptionList { height: 1fr; border: none; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss", "关闭")]

    def __init__(self, root: Path, explorer: Explorer, *, full_text: bool) -> None:
        super().__init__(classes="floating")
        self.root = root
        self.explorer = explorer
        self.full_text = full_text
        self.results: list[tuple[Path, str]] = []
        self.problem = ""  # 本次搜索没能完成的原因（没有 rg、超时、断线），显示在边框上

    def compose(self) -> ComposeResult:
        with Vertical() as card:
            card.border_title = (
                "Ctrl+Shift+F · 全文搜索" if self.full_text else "/ · 递归搜索当前目录"
            )
            card.border_subtitle = self._hint()
            yield Input(
                placeholder="输入内容关键词"
                if self.full_text
                else "文件名/路径，如：src test !snap",
                id="query",
            )
            yield OptionList(id="results", markup=False)  # 文件名里的 [] 不是标记

    def on_mount(self) -> None:
        self.query_one("#query", Input).focus()

    def _hint(self) -> str:
        if self.full_text:
            return "实时过滤 · Enter 打开 · Esc 关闭"
        return "空格=多条件 · !词=排除 · Enter 打开 · Esc 关闭"

    @work(exclusive=True)
    async def on_input_changed(self, event: Input.Changed) -> None:
        query = event.value.casefold().strip()
        listing = self.query_one("#results", OptionList)
        listing.clear_options()
        self.problem = ""
        self.results = []
        card = self.query_one(Vertical)
        card.border_subtitle = self._hint()
        if not query:
            return

        try:
            self.results = (
                await self._search_rg(query) if self.full_text else await self._filter_folder(query)
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self.problem = str(exc) or "搜索超时，请缩小范围"
        if self.problem:
            card.border_subtitle = Text(self.problem)
        listing.add_options(
            [f"[{kind}] {path.relative_to(self.root)}" for path, kind in self.results]
        )
        if self.results:
            listing.highlighted = 0

    async def _filter_folder(self, query: str) -> list[tuple[Path, str]]:
        return await filter_folder(self.root, self.explorer.folder, query)

    async def _search_rg(self, query: str) -> list[tuple[Path, str]]:
        results, self.problem = await search_text(self.root, query)
        return results

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._open()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._open(event.option_index)

    def _open(self, index: int | None = None) -> None:
        listing = self.query_one("#results", OptionList)
        index = listing.highlighted if index is None else index
        if index is None or not self.results:
            return
        path, kind = self.results[index]
        if kind == "目录":
            self.explorer._navigate(path)
        else:
            self.explorer.folder = path.parent
            self.explorer._open_preview(path, diff=False, staged=False)
        self.dismiss()
