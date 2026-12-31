"""Web files 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from xsgent.app import downloads
from xsgent.app.preferences import (
    load_collapsed_workspaces,
    load_known_workspaces,
    load_workspace_order,
    merge_workspace_order,
    save_collapsed_workspaces,
    save_workspace_order,
    set_workspace_hidden,
)
from xsgent.app.view import files as app_files
from xsgent.logs import get_logger
from xsgent.remote.active import (
    workspace_for,
)
from xsgent.web.hub_types import (
    Client,
    HubError,
    list_drives,
    text_arg,
)
from xsgent.web.preview import (
    BINARY_PREVIEW_KINDS,
    PreviewError,
    find_libreoffice,
    list_archive,
    preview_kind,
)
from xsgent.web.protocol import (
    FilesInspectRequest,
    FilesListRequest,
    FilesListResponse,
    FilesLocateRequest,
    FilesReadRequest,
    FilesReadResponse,
    FilesSearchRequest,
    FilesSearchResponse,
    FilesWriteRequest,
    FolderCreateResponse,
    FoldersCreateRequest,
    FoldersRequest,
    FoldersResponse,
    GitDiffRequest,
    GitDiffResponse,
    GitLogRequest,
    GitStatusRequest,
    GitStatusResponse,
    OpRouter,
    WorkspacesCollapseRequest,
    WorkspacesHideRequest,
    WorkspacesReorderRequest,
    WorkspacesReorderResponse,
    WorkspacesStateResponse,
    wire_args,
)
from xsgent.web.transcript import relative_label

_log = get_logger(__name__)

_WINDOWS_SYSTEM_DIRS = frozenset(
    {
        "$recycle.bin",
        "system volume information",
        "$winreagent",
        "config.msi",
        "recovery",
    }
)
_WINDOWS_INVALID_FOLDER_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def validate_folder_name(name: str, *, check_windows_rules: bool = True) -> None:
    """校验新建目录名：阻止路径穿越、控制字符以及 Windows 非法字符与保留设备名。"""
    if (
        not name
        or name in (".", "..")
        or any(ch in name for ch in "/\\\0")
        or any(ord(ch) < 32 for ch in name)
        or len(name.encode("utf-8")) > 255
    ):
        raise HubError(f"目录名不合法：{name!r}（不能为空、不能含 / 或 \\，也不能是 . 或 ..）")
    if check_windows_rules:
        if any(ch in _WINDOWS_INVALID_FOLDER_CHARS for ch in name):
            raise HubError(
                f"目录名不合法：{name!r}（不能包含 Windows 非法字符 <>:\"|?*）"
            )
        if name.endswith((" ", ".")):
            raise HubError(f"目录名不合法：{name!r}（末尾不能是空格或点号）")
        stem = name.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise HubError(f"目录名不合法：{name!r}（不能使用 Windows 系统保留名称）")


async def handle_files_inspect(hub: Any, client: Client, req: FilesInspectRequest) -> Any:
    """下载前确认：能不能下、保存成什么名字、多大；目录先数一遍，超限在这里就报错。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    plan = await asyncio.to_thread(downloads.plan, view.root, text_arg(args, "path"))
    return plan.summary()


async def handle_files_list(hub: Any, client: Client, req: FilesListRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    folder = hub.workspace_path(view, args)
    entries = await asyncio.to_thread(app_files.list_entries, view.root, folder)
    return {
        "path": relative_label(folder, view.root),
        "entries": [
            {"name": path.name, "path": relative_label(path, view.root), "folder": is_dir}
            for path, is_dir in entries
            if path != folder.parent
        ],
    }


async def handle_files_locate(hub: Any, client: Client, req: FilesLocateRequest) -> Any:
    """对话里提到的一批路径里，哪些是工作区里真实存在的文件或目录（给它们配下载按钮）。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    paths = args.get("paths")
    if not isinstance(paths, list):
        raise HubError("参数 paths 不合法")
    return await asyncio.to_thread(downloads.locate, view.root, paths)


async def handle_files_read(hub: Any, client: Client, req: FilesReadRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    path = hub.workspace_path(view, args)

    def load() -> dict[str, Any]:
        target, stamp, size = app_files.cache_key(view.root, path)
        workspace = workspace_for(view.root)
        rel = relative_label(path, view.root)
        result = {
            "path": rel,
            "stamp": str(stamp),  # 纳秒时间戳超出 JS 整数精度，用字符串
            "size": size,
            "truncated": False,
            "editable": False,
        }
        kind = preview_kind(target)
        if kind in BINARY_PREVIEW_KINDS:
            if kind == "archive":
                if workspace is not None:
                    return {
                        **result,
                        "kind": "message",
                        "text": "远程工作区的压缩包暂不支持在线展开，请下载后查看",
                    }
                try:
                    archive = list_archive(target)
                except PreviewError as exc:
                    return {**result, "kind": "message", "text": str(exc)}
                return {**result, "kind": "archive", "archive": archive}
            extra: dict[str, Any] = {}
            if kind in ("docx", "pptx", "office", "spreadsheet"):
                extra["libreoffice"] = workspace is None and find_libreoffice() is not None
            return {**result, "kind": kind, **extra}
        limit = app_files.PREVIEW_LIMIT
        if workspace is not None:
            data = workspace.read_bytes(target, limit + 1)
        else:
            with target.open("rb") as stream:
                data = stream.read(limit + 1)
        truncated = len(data) > limit
        result["truncated"] = truncated
        if b"\0" in data:
            return {**result, "kind": "message", "text": "二进制文件，无法预览"}
        try:
            # 截断可能切断最后一个多字节字符，只有这时才忽略解码错误
            text = data[:limit].decode("utf-8", "ignore" if truncated else "strict")
        except UnicodeDecodeError:
            return {**result, "kind": "message", "text": "无法按 UTF-8 解码"}
        return {
            **result,
            "kind": kind or "code",
            "text": text,
            "editable": workspace is None and not truncated,
        }

    return await asyncio.to_thread(load)


async def handle_files_search(hub: Any, client: Client, req: FilesSearchRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    query = text_arg(args, "query").casefold().strip()
    problem = ""
    if not query:
        return {"results": [], "problem": ""}
    if args.get("text"):
        results, problem = await app_files.search_text(view.root, query)
    else:
        results = await app_files.filter_folder(view.root, hub.workspace_path(view, args), query)
    return {
        "results": [
            {"path": relative_label(path, view.root), "kind": kind, "folder": kind == "目录"}
            for path, kind in results
        ],
        "problem": problem,
    }



def _detect_crlf(path: Path, *, chunk_size: int = 65536) -> bool:
    """分块流式检测文件是否包含 CRLF，命中即返回，避免整文件 read_bytes()。"""
    prev_cr = False
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            if (prev_cr and chunk.startswith(b"\n")) or b"\r\n" in chunk:
                return True
            prev_cr = chunk.endswith(b"\r")
    return False


async def handle_files_write(hub: Any, client: Client, req: FilesWriteRequest) -> Any:
    """保存网页里编辑的文件；打开后被别人（比如 Agent）改过时拒绝覆盖。"""
    args = wire_args(req)
    view = await hub.ensure_view(args)
    if workspace_for(view.root) is not None:
        raise HubError("远程工作区的文件请在终端里用编辑器修改")
    path, text, stamp = (
        hub.workspace_path(view, args),
        text_arg(args, "text"),
        text_arg(args, "stamp"),
    )

    def save() -> None:
        target, current, _ = app_files.cache_key(view.root, path)
        if str(current) != stamp:
            raise HubError("文件在你打开之后被修改过，请重新打开再编辑")
        body = text.replace("\r\n", "\n")
        if _detect_crlf(target):  # 文本框会把换行统一成 \n：按原文件还原
            body = body.replace("\n", "\r\n")
        target.write_bytes(body.encode("utf-8"))  # 原地写入，保留权限与硬链接

    await asyncio.to_thread(save)
    return await hub.handle(
        client, "files.read", {"session": args.get("session", ""), "path": args.get("path", "")}
    )


async def handle_folders(hub: Any, client: Client, req: FoldersRequest) -> Any:
    """浏览本机目录（新建会话时选工作区）。"""
    args = wire_args(req)
    del client
    folder = Path(text_arg(args, "path") or str(hub.root)).expanduser()

    def scan() -> dict[str, Any]:
        resolved = folder.resolve(strict=True)
        names: list[str] = []
        for entry in resolved.iterdir():
            name = entry.name
            if name.startswith("."):
                continue
            if os.name == "nt" and name.casefold() in _WINDOWS_SYSTEM_DIRS:
                continue
            try:
                if entry.is_dir():
                    names.append(name)
            except OSError:
                continue
        names.sort(key=str.casefold)
        return {
            "path": str(resolved),
            "parent": str(resolved.parent),
            "folders": names,
            "sep": os.sep,
            "drives": list_drives(),
        }

    return await asyncio.to_thread(scan)


async def handle_folders_create(hub: Any, client: Client, req: FoldersCreateRequest) -> Any:
    """在本机 parent 目录下新建一个名为 name 的子目录（新建会话前用），返回它的路径。"""
    args = wire_args(req)
    del client
    name = text_arg(args, "name").strip()
    validate_folder_name(name)
    parent = Path(text_arg(args, "parent") or str(hub.root)).expanduser()

    def create() -> str:
        base = parent.resolve(strict=True)
        if not base.is_dir():
            raise HubError(f"不是目录：{base}")
        target = base / name
        try:
            target.mkdir()
        except FileExistsError as exc:
            raise HubError(f"已存在同名文件或目录：{target}") from exc
        return str(target)

    try:
        path = await asyncio.to_thread(create)
    except FileNotFoundError as exc:
        raise HubError(f"目录不存在：{parent}") from exc
    except PermissionError as exc:
        raise HubError(f"没有权限在 {parent} 下创建目录") from exc
    _log.info("新建目录 %s", path)
    return {"path": path}


def _untracked_unified_diff(file_path: Path, rel_name: str, limit: int) -> tuple[str, bool]:
    """为未跟踪的新建文本文件合成 Unified Diff 预览；二进制文件返回提示。"""
    try:
        raw = file_path.read_bytes()
    except OSError:
        return "", False
    if b"\x00" in raw[:4096]:
        msg = (
            f"--- /dev/null\n+++ b/{rel_name}\n"
            f"@@ -0,0 +1 @@\n+[二进制文件，共 {len(raw)} 字节]"
        )
        return msg, False
    truncated = len(raw) > limit
    text = raw[:limit].decode("utf-8", "replace")
    lines = text.splitlines()
    header = f"--- /dev/null\n+++ b/{rel_name}\n@@ -0,0 +1,{len(lines)} @@\n"
    body = "\n".join(f"+{line}" for line in lines)
    return (header + body), truncated


async def handle_git_diff(hub: Any, client: Client, req: GitDiffRequest) -> Any:
    """某个文件的变更，或（带 commit 时）一次提交的完整内容。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    limit = app_files.PREVIEW_LIMIT
    if commit := text_arg(args, "commit"):
        if not all(char in "0123456789abcdef" for char in commit):
            raise HubError("提交号不合法")
        data = await app_files.git_bytes(view.root, *app_files.SHOW_ARGS, commit)
        text = data[:limit].decode("utf-8", "replace")
        return {"text": text or "没有变更", "truncated": len(data) > limit}

    target_path = hub.workspace_path(view, args)
    command = (*app_files.DIFF_ARGS, "--cached") if args.get("staged") else app_files.DIFF_ARGS
    name = relative_label(target_path, view.root)
    data = await app_files.git_bytes(view.root, *command, "--", name)
    if not data and not args.get("staged") and target_path.is_file():
        synth_text, synth_trunc = _untracked_unified_diff(target_path, name, limit)
        if synth_text:
            return {"text": synth_text, "truncated": synth_trunc}
    text = data[:limit].decode("utf-8", "replace")
    return {"text": text or "没有变更", "truncated": len(data) > limit}


async def handle_git_log(hub: Any, client: Client, req: GitLogRequest) -> Any:
    args = wire_args(req)
    del client
    from xsgent.app import git_graph

    view = await hub.ensure_view(args)
    scope = git_graph.normalize_scope(text_arg(args, "scope"))
    raw_limit = args.get("limit")
    limit = (
        raw_limit
        if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
        else git_graph.DEFAULT_LOG_LIMIT
    )
    command = git_graph.log_command(scope=scope, limit=limit)
    raw, status_raw = await asyncio.gather(
        app_files.git_bytes(view.root, *command),
        app_files.git_bytes(view.root, *app_files.STATUS_ARGS),
    )
    data = git_graph.build_log_page(raw, scope=scope, limit=limit).to_dict()
    data["branch"] = app_files.parse_branch(status_raw)
    return data


async def handle_git_status(hub: Any, client: Client, req: GitStatusRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    staged = bool(args.get("staged"))
    key = (str(view.root), staged)
    inflight = hub.git_status_inflight.get(key)
    if inflight is not None and not inflight.done():
        return await inflight

    async def _compute() -> dict[str, Any]:
        changes, status_raw = await asyncio.gather(
            app_files.git_changes(view.root, staged),
            app_files.git_bytes(view.root, *app_files.STATUS_ARGS),
        )
        branch = app_files.parse_branch(status_raw)
        return {
            "branch": branch,
            "changes": [
                {"path": relative_label(path, view.root), "status": status}
                for path, status in sorted(changes.items())
            ],
        }

    task = asyncio.create_task(_compute())
    hub.git_status_inflight[key] = task
    try:
        return await task
    finally:
        if hub.git_status_inflight.get(key) is task:
            hub.git_status_inflight.pop(key, None)


async def handle_workspaces_collapse(
    hub: Any, client: Client, req: WorkspacesCollapseRequest
) -> Any:
    args = wire_args(req)
    del client
    collapsed = load_collapsed_workspaces()
    key = text_arg(args, "workspace")
    (collapsed.add if args.get("collapsed") else collapsed.discard)(key)
    save_collapsed_workspaces(collapsed)


async def handle_workspaces_hide(hub: Any, client: Client, req: WorkspacesHideRequest) -> Any:
    """隐藏或恢复侧栏中的项目工作区（隐藏后在新建或继续聊该目录会话时自动复现）。"""
    args = wire_args(req)
    del client
    workspace = text_arg(args, "workspace").strip()
    if not workspace:
        raise HubError("参数 workspace 不能为空")
    hidden = bool(args.get("hidden", True))
    updated, changed = set_workspace_hidden(workspace, hidden)
    known = load_known_workspaces()
    payload = {"known": known, "hidden": sorted(updated)}
    if changed:
        hub.broadcast({"type": "workspaces", **payload})
    return payload


async def handle_workspaces_reorder(hub: Any, client: Client, req: WorkspacesReorderRequest) -> Any:
    args = wire_args(req)
    del client
    raw = args.get("order")
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise HubError("无效的工作区顺序")
    saved = merge_workspace_order(load_workspace_order(), raw)
    save_workspace_order(saved)
    hub.broadcast({"type": "workspaceOrder", "order": saved})
    return saved


def register(router: OpRouter) -> None:
    router.register("files.inspect", FilesInspectRequest, None, handle_files_inspect)
    router.register("files.list", FilesListRequest, FilesListResponse, handle_files_list)
    router.register("files.locate", FilesLocateRequest, None, handle_files_locate)
    router.register("files.read", FilesReadRequest, FilesReadResponse, handle_files_read)
    router.register("files.search", FilesSearchRequest, FilesSearchResponse, handle_files_search)
    router.register("files.write", FilesWriteRequest, FilesReadResponse, handle_files_write)
    router.register("folders", FoldersRequest, FoldersResponse, handle_folders)
    router.register(
        "folders.create", FoldersCreateRequest, FolderCreateResponse, handle_folders_create
    )
    router.register("git.diff", GitDiffRequest, GitDiffResponse, handle_git_diff)
    router.register("git.log", GitLogRequest, None, handle_git_log)
    router.register("git.status", GitStatusRequest, GitStatusResponse, handle_git_status)
    router.register(
        "workspaces.collapse", WorkspacesCollapseRequest, None, handle_workspaces_collapse
    )
    router.register(
        "workspaces.hide", WorkspacesHideRequest, WorkspacesStateResponse, handle_workspaces_hide
    )
    router.register(
        "workspaces.reorder",
        WorkspacesReorderRequest,
        WorkspacesReorderResponse,
        handle_workspaces_reorder,
    )
