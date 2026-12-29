"""Web turns 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from xsgent.agent.approval import ApprovalOutcome
from xsgent.agent.ask import AskOutcome, AskResponse, normalize_response
from xsgent.agent.choices import DIRECTION_ORDER, direction_label, record_user_choice
from xsgent.app.commands import CompletionContext
from xsgent.app.view.branch_names import branch_names
from xsgent.app.view.display import (
    subagent_state,
)
from xsgent.app.view.slash_menu import build_slash_menu_items
from xsgent.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    Attachment,
    attachment_from_dict,
)
from xsgent.config import (
    xsgent_home,
)
from xsgent.logs import get_logger
from xsgent.web.hub_types import (
    MAX_REQUEST_ID_LEN,
    Client,
    HubError,
    QueuedInput,
    text_arg,
)
from xsgent.web.protocol import (
    ApproveRequest,
    AskRespondRequest,
    BranchTakeoverRequest,
    CompleteRequest,
    CompleteResponse,
    InputRequest,
    InterruptRequest,
    ItemQueryRequest,
    OpRouter,
    PermissionCycleRequest,
    PermissionUpdateRequest,
    PermissionUpdateResponse,
    QueueClearRequest,
    QueueResumeRequest,
    SessionTreeRequest,
    SessionTreeResponse,
    StagedInjectRequest,
    StagedRemoveRequest,
    StagedTakeAllRequest,
    StagedTakeRequest,
    SubagentRequest,
    WorktreeRequest,
    WorktreeResponse,
    WorktreeTreeRequest,
    WorktreeTreeResponse,
    wire_args,
)

_log = get_logger(__name__)


async def handle_approve(hub: Any, client: Client, req: ApproveRequest) -> Any:
    """只有明确的允许才放行；其余取值一律按拒绝处理。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    wanted = text_arg(args, "approval")
    pending = next((p for p in view.approvals if p.request.request_id == wanted), None)
    if pending is None or pending.future.done():
        raise HubError("这条审批已经处理过了")
    outcome = {
        "once": ApprovalOutcome.ALLOWED_ONCE,
        "session": ApprovalOutcome.ALLOWED_SESSION
        if pending.request.rule is not None
        else ApprovalOutcome.REJECTED,
    }.get(text_arg(args, "outcome"), ApprovalOutcome.REJECTED)
    pending.future.set_result(outcome)


async def handle_ask_respond(hub: Any, client: Client, req: AskRespondRequest) -> Any:
    """回答一次挂起的提问：answer 选项 / custom 自定义文本 / skip 跳过。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    wanted = text_arg(args, "ask")
    pending = next((p for p in view.asks if p.request.request_id == wanted), None)
    if pending is None or pending.future.done():
        raise HubError("这条提问已经处理过了")
    choice = text_arg(args, "outcome")
    if choice == "answer":
        response = AskResponse(AskOutcome.ANSWERED, option_id=text_arg(args, "option"))
    elif choice == "custom":
        response = AskResponse(AskOutcome.CUSTOM, text=text_arg(args, "text"))
    elif choice == "skip":
        response = AskResponse(AskOutcome.SKIPPED)
    else:
        raise HubError("不支持的提问回答类型")
    normalized = normalize_response(pending.request, response)
    if normalized is None:
        raise HubError("回答内容不符合这道题的要求")
    ask_options = [
        {
            "text": opt.label,
            "direction": DIRECTION_ORDER[idx % len(DIRECTION_ORDER)],
            "label": direction_label(DIRECTION_ORDER[idx % len(DIRECTION_ORDER)]),
            "recommended": bool(getattr(opt, "recommended", False)),
        }
        for idx, opt in enumerate(getattr(pending.request, "options", ()) or ())
    ]
    sel_idx: int | None = None
    sel_text = ""
    followed_rec: bool | None = None
    direction = "custom"
    outcome = "custom"
    if normalized.outcome == AskOutcome.ANSWERED and normalized.option_id:
        outcome = "picked"
        for idx, opt in enumerate(getattr(pending.request, "options", ()) or ()):
            if opt.id == normalized.option_id:
                sel_idx = idx
                sel_text = opt.label
                direction = DIRECTION_ORDER[idx % len(DIRECTION_ORDER)]
                if any(bool(getattr(o, "recommended", False)) for o in pending.request.options):
                    followed_rec = bool(getattr(opt, "recommended", False))
                break
    elif normalized.outcome == AskOutcome.CUSTOM:
        outcome = "custom"
        sel_text = normalized.text or ""
    elif normalized.outcome == AskOutcome.SKIPPED:
        outcome = "skipped"
        sel_text = "跳过"
    if ask_options or sel_text:
        record_user_choice(
            view.session,
            source="ask_user",
            options=ask_options,
            selected_text=sel_text,
            selected_index=sel_idx,
            direction=direction,
            outcome=outcome,
            followed_recommended=followed_rec,
        )
    pending.future.set_result(normalized)


async def handle_complete(hub: Any, client: Client, req: CompleteRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    context = CompletionContext(
        settings=hub.settings,
        session=view.session,
        store=hub.store,
        root=view.root,
        extensions=hub.extensions_for_view(view),
    )
    items = build_slash_menu_items(
        text_arg(args, "line"), hub.settings, view.session, context=context
    )
    return [{"value": value, "label": label, "text": text} for value, label, text in items]


async def handle_input(hub: Any, client: Client, req: InputRequest) -> Any:
    """提交一条输入；需要界面配合的命令返回 ``{"ui": …}`` 由浏览器打开对应窗口。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    if view.session.archived:
        raise HubError("会话已归档，请先恢复再运行")
    raw_req_id = args.get("requestId") if "requestId" in args else args.get("request_id")
    if raw_req_id is None:
        request_id = ""
    elif isinstance(raw_req_id, str):
        request_id = raw_req_id.strip()
    else:
        raise HubError("参数 requestId 不合法")
    if len(request_id) > MAX_REQUEST_ID_LEN:
        raise HubError(f"参数 requestId 长度不能超过 {MAX_REQUEST_ID_LEN}")
    text = text_arg(args, "text").strip()
    raw_attachments = args.get("attachments")
    attachments: list[Attachment] = []
    if raw_attachments is not None:
        if not isinstance(raw_attachments, list):
            raise HubError("参数 attachments 不合法")
        if len(raw_attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
            raise HubError(f"单条消息最多附带 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件")
        uploads_dir = xsgent_home() / "uploads" / view.session.id
        for raw in raw_attachments:
            if not isinstance(raw, dict):
                raise HubError("附件格式不合法")
            try:
                attachments.append(
                    attachment_from_dict(raw, uploads_dir=uploads_dir, root=view.root)
                )
            except ValueError as exc:
                raise HubError(str(exc)) from exc
    attachment_tuple = tuple(attachments)
    if not text and not attachment_tuple:
        return {}
    if request_id:
        is_dup, cached = await hub.inbox.begin_idempotent(view.session.id, request_id)
        if is_dup:
            base = dict(cached) if isinstance(cached, dict) else {}
            return {**base, "deduplicated": True}
    committed = False
    try:
        result = await hub.dispatch_input(view, args, text, attachment_tuple, request_id=request_id)
        if request_id:
            hub.inbox.commit_idempotent(view.session.id, request_id, result)
            committed = True
        return result
    finally:
        if request_id and not committed:
            hub.inbox.abort_idempotent(view.session.id, request_id)


async def handle_interrupt(hub: Any, client: Client, req: InterruptRequest) -> Any:
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    if view.task is None or view.cancelling:
        return
    view.cancelling = True
    view.pending_after_cancel = False
    # 中断时保留排队/未送达的插话消息，置为暂停态，便于用户通过发送按钮恢复
    if view.interjections:
        hub.prepend_queue(view, view.interjections)
        view.interjections.clear()
    kept = len(view.queue)
    if kept:
        view.queue_paused = True
    view.session.request_cancel("user_stop", "user")
    view.task.cancel()
    if kept:
        hub.toast(f"已中断，保留 {kept} 条排队消息（点击发送按钮可恢复）")


async def handle_item(hub: Any, client: Client, req: ItemQueryRequest) -> Any:
    """展开工具行：取完整参数与结果。带 child 时查子代理会话里的条目。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    item_id = text_arg(args, "item")
    if child := text_arg(args, "child"):
        items = hub.child_items(view, child)[1]
        item = next((entry for entry in items if entry.id == item_id), None)
    else:
        item = view.renderer.find(item_id)
    if item is None:
        raise HubError("找不到这条记录")
    return item.details()


async def handle_permission_cycle(hub: Any, client: Client, req: PermissionCycleRequest) -> Any:
    """与 Shift+Tab 相同：只在两档安全预设之间切换，不会切入 danger-full-access。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    writable = view.session.permission.preset_name == "workspace-write"
    hub.switch_permission(view, "read-only" if writable else "workspace-write")


async def handle_permission_update(hub: Any, client: Client, req: PermissionUpdateRequest) -> Any:
    """Apply a UI permission change to the viewed session, never enqueue it.

    Reject stale controls rather than applying an action to a newer permission
    state. Session/Hub retain the actual permission and propagation semantics.
    """
    if not req.session or req.session not in client.sessions:
        raise HubError("会话已切换，请重新打开权限面板")
    view = await hub.ensure_view(wire_args(req))
    if view.session.id != req.session or req.session not in client.sessions:
        raise HubError("会话已切换，请重新打开权限面板")
    if view.session.archived:
        raise HubError("会话已归档，请先恢复")
    state = view.session.permission
    if (state.preset_name, state.describe(), state.strict_isolation, state.network_mode) != (
        req.expected_preset, req.expected_label, req.expected_strict, req.expected_network
    ):
        raise HubError("权限已变化，请刷新后重新操作")
    # The existing slash commands retain their original semantics.
    # A control-panel change is not an input that may execute later.
    if req.action == "forget-all":
        removed = view.session.remove_approval_rules(list(view.session.approval_rules))
        hub.synced(view.session)
        return {"removed": len(removed)}
    try:
        hub.switch_permission(view, req.action)
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    return {"removed": 0}


async def handle_queue_clear(hub: Any, client: Client, req: QueueClearRequest) -> Any:
    """清空暂停或等待中的排队消息。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    hub.clear_queue(view)
    view.queue_paused = False
    view.pending_after_cancel = False
    hub.changed(view)


async def handle_queue_resume(hub: Any, client: Client, req: QueueResumeRequest) -> Any:
    """恢复发送因中断而暂停的排队消息；若队列为空但暂存区有消息则启动暂存消息。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    if view.session.archived:
        raise HubError("会话已归档，请先恢复再运行")
    hub.remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
    if view.queue:
        view.queue_paused = False
        view.pending_after_cancel = False
        if not view.running:
            nxt, item_id, request_id = hub.pop_queue(view)
            if isinstance(nxt, QueuedInput):
                hub.start_input(
                    view,
                    nxt.text,
                    attachments=nxt.attachments,
                    request_id=request_id,
                    inbox_item_id=item_id,
                )
            else:
                hub.start_input(view, str(nxt), request_id=request_id, inbox_item_id=item_id)
        hub.changed(view)
        return {"resumed": True}
    staged_index = hub.first_auto_staged_index(view)
    if staged_index is not None:
        view.queue_paused = False
        view.pending_after_cancel = False
        if not view.running:
            nxt_staged = view.staged.pop(staged_index)
            hub.inbox.claim_item(view.session.id, nxt_staged.id)
            hub.persist_staged(view)
            hub.start_input(
                view,
                nxt_staged.text,
                attachments=nxt_staged.attachments,
                request_id=nxt_staged.request_id,
                inbox_item_id=nxt_staged.id,
            )
        hub.changed(view)
        return {"resumed": True, "source": "staged"}
    view.queue_paused = False
    view.pending_after_cancel = False
    hub.changed(view)
    return {"resumed": False}


async def handle_staged_inject(hub: Any, client: Client, req: StagedInjectRequest) -> Any:
    """将暂存消息立即插入当前运行回合；若正在取消则降级入队，空闲则直接启动。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    if view.session.archived:
        raise HubError("会话已归档，请先恢复再运行")
    hub.remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
    item_id = text_arg(args, "id")
    idle_start = not view.running
    item = hub.pop_staged(view, item_id, keep_claimed=idle_start)
    if view.running:
        if view.cancelling:
            hub.enqueue(
                view,
                QueuedInput(item.text, item.attachments) if item.attachments else item.text,
                request_id=item.request_id,
            )
            if not view.queue_paused:
                view.pending_after_cancel = True
            view.renderer.aside(hub.cancel_queue_note(view))
            hub.changed(view)
            return {"mode": "queued"}
        if item.attachments:
            hub.enqueue(
                view,
                QueuedInput(item.text, item.attachments),
                request_id=item.request_id,
            )
            view.renderer.aside(f"带附件的消息暂不支持直接插话，已排队（第 {len(view.queue)} 条）")
            hub.changed(view)
            return {"mode": "queued"}
        return {"mode": hub.inject_or_queue(view, item.text, request_id=item.request_id)}
    hub.start_input(
        view,
        item.text,
        attachments=item.attachments,
        request_id=item.request_id,
        inbox_item_id=item.id,
    )
    return {"mode": "started"}


async def handle_staged_remove(hub: Any, client: Client, req: StagedRemoveRequest) -> Any:
    """从暂存区删除一条消息。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    hub.pop_staged(view, text_arg(args, "id"))
    hub.changed(view)


async def handle_staged_take(hub: Any, client: Client, req: StagedTakeRequest) -> Any:
    """取出一条暂存消息放回输入框，方便编辑或补充。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    item = hub.pop_staged(view, text_arg(args, "id"))
    hub.changed(view)
    result: dict[str, Any] = {"text": item.text}
    if item.attachments:
        result["attachments"] = [att.payload() for att in item.attachments]
    return result


async def handle_staged_take_all(hub: Any, client: Client, req: StagedTakeAllRequest) -> Any:
    """按顺序取出全部暂存消息，供用户在输入框里统一补充或合并发送。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    texts = [item.text for item in view.staged if item.text]
    attachments = [att.payload() for item in view.staged for att in item.attachments]
    for item in view.staged:
        hub.inbox.remove(view.session.id, item.id)
    view.staged.clear()
    hub.persist_staged(view)
    hub.changed(view)
    result: dict[str, Any] = {"text": "\n\n".join(texts)}
    if attachments:
        result["attachments"] = attachments
    return result


async def handle_subagent(hub: Any, client: Client, req: SubagentRequest) -> Any:
    """子代理内部调用；``seen`` 与当前版本相同时只回版本号，供浏览器轮询。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    child_id = text_arg(args, "child")
    child, items = hub.child_items(view, child_id)
    row = view.session.subagents[child_id]
    draft = len(items[-1].data["text"]) if items and items[-1].id == "draft" else 0
    version = f"{subagent_state(row)[0]}:{len(child.messages)}:{draft}"
    if version == text_arg(args, "seen"):
        return {"version": version}
    usage = child.usage.total_tokens or (row.get("usage") or {}).get("total_tokens", 0)
    return {
        "version": version,
        "running": row.get("status") == "running",
        "title": branch_names(view.session.subagents)[child_id],
        "header": f"{subagent_state(row)[0]} · {row.get('description', '')} · "
        f"{len(child.messages)} 条消息 · {usage} tokens",
        "items": [item.payload() for item in items],
    }


async def handle_session_tree(hub: Any, client: Client, req: SessionTreeRequest) -> Any:
    """仅读取打开的根会话日志，不枚举工作区或其他会话。"""
    del client
    view = await hub.ensure_view(wire_args(req))
    events = await asyncio.to_thread(view.session_tree.read, hub.store, view.session.id)
    return {"events": events}


async def handle_worktree(hub: Any, client: Client, req: WorktreeRequest) -> Any:
    """一等 worktree 控制面：list / status / diff / apply / rm / prune。"""
    args = wire_args(req)
    del client
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    view = await hub.ensure_view(args)
    action = text_arg(args, "action") or "list"
    store = WorktreeStore(view.root)
    try:
        if action == "list":
            data: Any = await asyncio.to_thread(
                store.list, include_all=bool(args.get("all", False))
            )
        elif action == "status":
            data = await asyncio.to_thread(store.status, text_arg(args, "worktree_id"))
        elif action == "diff":
            data = await asyncio.to_thread(
                store.diff,
                text_arg(args, "worktree_id"),
                stat_only=bool(args.get("stat_only", False)),
                max_bytes=int(args.get("max_bytes", 12000)),
            )
        elif action == "apply":
            data = await asyncio.to_thread(
                store.apply,
                text_arg(args, "worktree_id"),
                check_only=bool(args.get("check_only", False)),
                cleanup=bool(args.get("cleanup", False)),
                session_id=view.session.id,
            )
            if not args.get("check_only") and data.get("applied") is True:
                view.session.record_telemetry(
                    "worktree/applied",
                    {
                        "worktree_id": data.get("id"),
                        "check_only": False,
                        "ok": True,
                    },
                )
        elif action == "rm":
            data = await asyncio.to_thread(
                store.rm,
                text_arg(args, "worktree_id"),
                force=bool(args.get("force", False)),
                keep_branch=bool(args.get("keep_branch", False)),
            )
        elif action == "prune":
            data = await asyncio.to_thread(store.prune, dry_run=bool(args.get("dry_run", False)))
        else:
            raise HubError(f"不支持的 worktree 操作：{action}")
    except WorktreeError as exc:
        raise HubError(exc.to_tool_message()) from exc
    if action in ("rm", "prune") or (action == "apply" and not args.get("check_only")):
        from xsgent.app.branch_tree import clear_branch_tree_cache

        clear_branch_tree_cache()
        rows: list[Any] = []
        with contextlib.suppress(Exception):
            rows = await asyncio.to_thread(store.list, include_all=True)
        hub.publish(view, {"type": "worktrees", "action": action, "rows": rows})
    return {"ok": True, "action": action, "data": data}


async def handle_branch_takeover(hub: Any, client: Client, req: BranchTakeoverRequest) -> Any:
    """设计 0030 §4 P0-1：分支恢复预检与原子接管（按 handoff_id + revision 去重）。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore
    from xsgent.app.branch_recovery import (
        claim_recovery,
        load_latest_manifest,
        precheck_recovery,
    )
    from xsgent.remote.active import workspace_for

    is_remote = view.session.remote is not None or workspace_for(view.root) is not None
    handoff_id = text_arg(args, "handoffId") or text_arg(args, "handoff_id")
    worktree_id = text_arg(args, "worktreeId") or text_arg(args, "worktree_id")
    child_id = text_arg(args, "childId") or text_arg(args, "child_id")
    precheck_only = bool(args.get("precheckOnly") or args.get("precheck_only"))
    explicit_budget = args.get("explicitBudgetMs", args.get("explicit_budget_ms"))

    target_root = view.root
    if worktree_id and not is_remote:
        try:
            rec = await asyncio.to_thread(WorktreeStore(view.root).resolve, worktree_id)
            wt_path = rec.to_worktree().path
            if wt_path.is_dir():
                target_root = wt_path
        except WorktreeError:
            pass

    writer_alive = False
    if child_id:
        sub_row = view.session.subagents.get(child_id)
        if isinstance(sub_row, dict) and sub_row.get("status") == "running":
            writer_alive = True

    manifest = await asyncio.to_thread(load_latest_manifest, target_root, handoff_id or None)
    if manifest is None and target_root != view.root:
        manifest = await asyncio.to_thread(load_latest_manifest, view.root, handoff_id or None)
        if manifest is not None:
            target_root = view.root
    if manifest is None:
        return {
            "ok": False,
            "state": "not_found",
            "reasons": ["handoff_not_found"],
            "message": "未找到可接管的交接清单（handoff）",
        }

    if precheck_only:
        return await asyncio.to_thread(
            precheck_recovery,
            target_root,
            manifest,
            writer_alive=writer_alive,
            remote=is_remote,
        )

    holder = f"web:{view.session.id}"
    result = await asyncio.to_thread(
        claim_recovery,
        target_root,
        manifest,
        holder=holder,
        writer_alive=writer_alive,
        explicit_budget_ms=explicit_budget if isinstance(explicit_budget, int) else None,
        remote=is_remote,
    )
    if result.get("ok"):
        view.session.record_telemetry(
            "branch/takeover",
            {
                "handoff_id": result.get("handoff_id"),
                "revision": result.get("revision"),
                "worktree_id": result.get("worktree_id"),
                "new_run_id": result.get("new_run_id"),
                "deduplicated": bool(result.get("deduplicated")),
            },
        )
        hub.publish(view, {"type": "subagents", "rows": hub.subagent_rows(view)})
    return result


async def handle_worktree_tree(hub: Any, client: Client, req: WorktreeTreeRequest) -> Any:
    """只读 worktree 分支树：远程拦截、参数钳制、in-flight 合并与按会话标注。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    from xsgent.remote.active import workspace_for

    if view.session.remote is not None or workspace_for(view.root) is not None:
        return {
            "available": False,
            "reason": "remote_unsupported",
            "message": "远程工作区暂不支持 worktree 分支树",
            "main": None,
            "hiddenCount": 0,
            "pruneCandidates": 0,
            "branches": [],
        }
    from xsgent.app.branch_tree import annotate_branch_tree, build_branch_tree

    main_limit = max(1, min(int(req.main_limit), 100))
    branch_limit = max(1, min(int(req.branch_limit), 200))
    include_all = bool(req.include_all)
    key = (str(view.root), include_all, main_limit, branch_limit)
    inflight = hub.branch_tree_inflight.get(key)
    if inflight is not None and not inflight.done():
        task = inflight
    else:

        async def _compute() -> dict[str, Any]:
            return await asyncio.to_thread(
                build_branch_tree,
                view.root,
                include_all=include_all,
                main_limit=main_limit,
                branch_limit=branch_limit,
            )

        task = asyncio.create_task(_compute())
        hub.branch_tree_inflight[key] = task
    try:
        raw = await task
    finally:
        if hub.branch_tree_inflight.get(key) is task:
            hub.branch_tree_inflight.pop(key, None)
    return annotate_branch_tree(raw, view.session.id)


def register(router: OpRouter) -> None:
    router.register("approve", ApproveRequest, None, handle_approve)
    router.register("ask.respond", AskRespondRequest, None, handle_ask_respond)
    router.register("complete", CompleteRequest, CompleteResponse, handle_complete)
    router.register("input", InputRequest, None, handle_input)
    router.register("interrupt", InterruptRequest, None, handle_interrupt)
    router.register("item", ItemQueryRequest, None, handle_item)
    router.register("permission.cycle", PermissionCycleRequest, None, handle_permission_cycle)
    router.register(
        "permission.update", PermissionUpdateRequest, PermissionUpdateResponse,
        handle_permission_update
    )
    router.register("queue.clear", QueueClearRequest, None, handle_queue_clear)
    router.register("queue.resume", QueueResumeRequest, None, handle_queue_resume)
    router.register("staged.inject", StagedInjectRequest, None, handle_staged_inject)
    router.register("staged.remove", StagedRemoveRequest, None, handle_staged_remove)
    router.register("staged.take", StagedTakeRequest, None, handle_staged_take)
    router.register("staged.take_all", StagedTakeAllRequest, None, handle_staged_take_all)
    router.register("session.tree", SessionTreeRequest, SessionTreeResponse, handle_session_tree)
    router.register("subagent", SubagentRequest, None, handle_subagent)
    router.register("worktree", WorktreeRequest, WorktreeResponse, handle_worktree)
    router.register(
        "worktree.tree", WorktreeTreeRequest, WorktreeTreeResponse, handle_worktree_tree
    )
    router.register("branch.takeover", BranchTakeoverRequest, None, handle_branch_takeover)
