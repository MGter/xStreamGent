"""审计相关 HTTP 路由分组（0037 PR3：最小绑定、统一鉴权与来源校验，零全局 Hub）。"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from xsgent.app.audit.economics import effective_model_prices, price_snapshot_revision
from xsgent.redaction_categories import canonical_redaction_category, project_redaction_counts
from xsgent.web.hub import Hub, HubError, View
from xsgent.web.read_cache import (
    ReadCacheBusy,
    sessions_dir_fingerprint,
    single_session_fingerprint,
)


class _PrivateDownload(FileResponse):
    def __init__(self, *args: Any, cleanup: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._cleanup()


ALLOWED_REVIEW_VERDICTS = frozenset({"approved", "flagged", "actionable", "resolved", "reopened"})


@dataclass(frozen=True)
class AuditRouteBindings:
    """审计 HTTP 路由所需的最小单应用实例绑定（不携带全局可变状态或原始 token）。"""

    hub: Hub
    is_allowed: Callable[[Request], bool]
    same_origin: Callable[[Request], bool]
    resolve_session_id: Callable[[str], str]
    view_for: Callable[[Request], Awaitable[View]]
    read_json_body: Callable[[Request], Awaitable[dict[str, Any]]]
    user_errors: tuple[type[BaseException], ...]


def make_audit_routes(bindings: AuditRouteBindings) -> list[Route]:
    """构建 ``/api/audit/*`` 路由列表，复用宿主应用的统一认证与同源校验。"""
    hub = bindings.hub
    audit_cache = hub.read_cache
    user_errors = bindings.user_errors

    async def audit_data(request: Request) -> Response:
        """返回脱敏后的会话审计 JSON（支持任意历史会话，附带统一 view_model）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id") or request.query_params.get("session") or ""
            ).strip()
            sid = (
                bindings.resolve_session_id(raw_sid)
                if raw_sid
                else (await bindings.view_for(request)).session.id
            )
            from xsgent.app.audit import build_audit_view_model, prepare_export_audit

            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            cfg = await asyncio.to_thread(load_redact_rules_config)
            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = single_session_fingerprint(hub.store.directory, sid)
            prices = await asyncio.to_thread(effective_model_prices, hub.settings)
            price_revision = price_snapshot_revision(prices)

            async def _compute_single() -> dict[str, Any]:
                def _work() -> dict[str, Any]:
                    doc, _ = prepare_export_audit(
                        hub.store,
                        sid,
                        prices=prices,
                        profile=profile,  # type: ignore[arg-type]
                        session=RedactionSession(profile=profile, config=cfg),  # type: ignore[arg-type]
                    )
                    doc["view_model"] = build_audit_view_model(doc)
                    return doc

                return await asyncio.to_thread(_work)

            audit_doc = await audit_cache.get_or_compute(
                f"audit:single:{sid}:{profile}:{cfg.revision}:{price_revision}",
                fp,
                _compute_single,
                force_refresh=force_refresh,
            )
            if (await asyncio.to_thread(load_redact_rules_config)).revision != cfg.revision:
                return _stale()
            return JSONResponse(audit_doc, headers=common_headers)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ReadCacheBusy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "1"})
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_multi_data(request: Request) -> Response:
        """返回脱敏后的跨会话统计与 RSI 趋势 JSON（附带 session_id 与统一 view_model）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.app.audit import (
                build_multi_audit_view_model,
                build_multi_session_audit,
                parse_since_days,
                redact_audit_payload,
            )

            since = request.query_params.get("since", "14d")
            days = None if since == "all" else parse_since_days(since)
            archetype = request.query_params.get("archetype") or None
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            include_benign = request.query_params.get("include_benign") in ("1", "true")

            cfg = await asyncio.to_thread(load_redact_rules_config)

            prices = await asyncio.to_thread(effective_model_prices, hub.settings)
            price_revision = price_snapshot_revision(prices)

            def _build() -> dict[str, Any]:
                raw = build_multi_session_audit(
                    hub.store,
                    since_days=days,
                    archetype=archetype,
                    include_benign_cmds=include_benign,
                    prices=prices,
                )
                cleaned, _ = redact_audit_payload(
                    raw,
                    profile=profile,  # type: ignore[arg-type]
                    session=RedactionSession(profile=profile, config=cfg),  # type: ignore[arg-type]
                )
                rows = cleaned.get("sessions")
                if isinstance(rows, list):
                    cleaned["sessions"] = [
                        {**r, "session_id": r.get("session_id") or r.get("id")}
                        if isinstance(r, dict)
                        else r
                        for r in rows
                    ]
                cleaned["view_model"] = build_multi_audit_view_model(cleaned)
                return cleaned

            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = sessions_dir_fingerprint(hub.store.directory)
            cache_key = (
                f"audit:multi:{since}:{archetype or ''}:{profile}:"
                f"{int(include_benign)}:{cfg.revision}:{price_revision}"
            )
            multi = await audit_cache.get_or_compute(
                cache_key,
                fp,
                lambda: asyncio.to_thread(_build),
                force_refresh=force_refresh,
            )
            if (await asyncio.to_thread(load_redact_rules_config)).revision != cfg.revision:
                return _stale()
            return JSONResponse(multi, headers=common_headers)
        except ReadCacheBusy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "1"})
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_choices_data(request: Request) -> Response:
        """返回跨会话用户决策偏好审计（KPI、五视角评分、偏好画像与明细）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.agent.choices import build_user_choice_audit
            from xsgent.app.audit import parse_since_days

            since = request.query_params.get("since", "30d")
            session_id = request.query_params.get("session", "").strip()
            days = None if (session_id or since == "all") else parse_since_days(since)
            data = await asyncio.to_thread(
                build_user_choice_audit,
                days=days,
                session_id=session_id or None,
            )
            return JSONResponse(data)
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_traces_data(request: Request) -> Response:
        """返回全链路运行轨迹审计（建议曝光/改写、压缩、截断、推理策略、MCP、恢复、定时任务、远端/沙箱）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.agent.choices import load_choice_history
            from xsgent.agent.trace_audit import (
                build_lifecycle_traces_audit,
                read_global_trace_snapshot,
            )
            from xsgent.app.audit import parse_since_days

            since = request.query_params.get("since", "30d")
            session_id = request.query_params.get("session", "").strip()
            session_only = request.query_params.get("session_only", "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            days = (
                None
                if (since == "all" or (session_id and session_only))
                else parse_since_days(since)
            )

            def _build() -> dict[str, Any]:
                sess_events = (
                    hub.store.read_events(session_id)
                    if session_id and hub.store.exists(session_id)
                    else []
                )
                if session_id and session_only:
                    scoped_global = read_global_trace_snapshot(
                        since_days=None, session_id=session_id
                    )
                    return build_lifecycle_traces_audit(
                        session_events=sess_events,
                        choice_events=load_choice_history(days=None, session_id=session_id),
                        global_events=scoped_global.events,
                        global_coverage=scoped_global.coverage,
                        since_days=None,
                    )
                return build_lifecycle_traces_audit(
                    session_events=sess_events,
                    choice_events=load_choice_history(days=days),
                    since_days=days,
                )

            data = await asyncio.to_thread(_build)
            return JSONResponse(data)
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_review_route(request: Request) -> Response:
        """记录人工审计结论（独立写入 audit-review.json）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            sid = bindings.resolve_session_id(str(payload.get("session_id") or ""))
            verdict = str(payload.get("verdict") or "").strip().lower()
            if verdict not in ALLOWED_REVIEW_VERDICTS:
                allowed = ", ".join(sorted(ALLOWED_REVIEW_VERDICTS))
                raise HubError(f"非法的 verdict：{verdict or '（空）'}（可选：{allowed}）")
            note = str(payload.get("note") or "")
            raw_tags = payload.get("tags")
            tags = (
                [str(t).strip() for t in raw_tags if str(t).strip()]
                if isinstance(raw_tags, list)
                else []
            )
            linked_commit = str(payload.get("linked_commit") or "").strip() or None
            linked_eval_task = str(payload.get("linked_eval_task") or "").strip() or None

            from xsgent.app.audit import append_review_entry

            review_doc = await asyncio.to_thread(
                append_review_entry,
                hub.store,
                sid,
                verdict=verdict,
                reviewer="human",
                note=note,
                tags=tags,
                linked_commit=linked_commit,
                linked_eval_task=linked_eval_task,
            )
            audit_cache.invalidate_prefix("audit:")
            return JSONResponse({"session_id": sid, "review": review_doc})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_to_eval_route(request: Request) -> Response:
        """将指定会话（或回合）脱敏转为回归评测任务骨架（支持 dry_run 预审）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            sid = bindings.resolve_session_id(str(payload.get("session_id") or ""))
            name = str(payload.get("name") or "").strip() or f"audit-{sid[:12]}"
            turn_id = str(payload.get("turn_id") or "").strip() or None
            dry_run = bool(payload.get("dry_run", False))
            check_command = str(payload.get("check_command") or "").strip() or None
            candidate_root = hub.root / "evals" / "tasks"
            out_root = candidate_root if candidate_root.is_dir() else None

            from xsgent.app.audit import generate_eval_skeleton

            result = await asyncio.to_thread(
                generate_eval_skeleton,
                hub.store,
                sid,
                name=name,
                turn_id=turn_id,
                out_root=out_root,
                dry_run=dry_run,
                check_command=check_command,
            )
            return JSONResponse({"session_id": sid, "name": name, "dry_run": dry_run, **result})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_compare_data(request: Request) -> Response:
        """返回脱敏后的 Harness Cohort 对比 JSON（设计 0013 §2.4）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.app.audit import (
                build_cohort_comparison,
                parse_since_days,
                redact_audit_payload,
            )

            split_date = (request.query_params.get("split_date") or "").strip() or None
            from_commit = (request.query_params.get("from_commit") or "").strip() or None
            to_commit = (request.query_params.get("to_commit") or "").strip() or None
            from_version = (request.query_params.get("from_version") or "").strip() or None
            to_version = (request.query_params.get("to_version") or "").strip() or None
            since = (request.query_params.get("since") or "").strip() or None
            model = (request.query_params.get("model") or "").strip() or None
            archetype = (request.query_params.get("archetype") or "").strip() or None
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"

            if not any([split_date, from_commit, to_commit, from_version, to_version]):
                return JSONResponse(
                    {
                        "error": (
                            "缺少切片参数：请提供 split_date、from_commit/to_commit "
                            "或 from_version/to_version 之一"
                        )
                    },
                    status_code=400,
                )
            if split_date is not None:
                try:
                    datetime.strptime(split_date, "%Y-%m-%d")
                except ValueError:
                    return JSONResponse(
                        {"error": f"split_date 格式须为 YYYY-MM-DD：{split_date}"},
                        status_code=400,
                    )

            since_days = (
                None if (since is None or since.lower() == "all") else parse_since_days(since)
            )

            prices = await asyncio.to_thread(effective_model_prices, hub.settings)
            price_revision = price_snapshot_revision(prices)

            def _build_compare() -> dict[str, Any]:
                raw = build_cohort_comparison(
                    hub.store,
                    split_date=split_date,
                    from_commit=from_commit,
                    to_commit=to_commit,
                    from_version=from_version,
                    to_version=to_version,
                    since_days=since_days,
                    model=model,
                    archetype=archetype,
                    prices=prices,
                )
                cleaned, _ = redact_audit_payload(
                    raw,
                    profile=profile,  # type: ignore[arg-type]
                )
                return cleaned

            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = sessions_dir_fingerprint(hub.store.directory)
            compare_key = (
                f"audit:compare:{split_date}:{from_commit}:{to_commit}:"
                f"{from_version}:{to_version}:{since}:{model}:{archetype}:{profile}:{price_revision}"
            )
            report = await audit_cache.get_or_compute(
                compare_key,
                fp,
                lambda: asyncio.to_thread(_build_compare),
                force_refresh=force_refresh,
            )
            return JSONResponse(report)
        except ReadCacheBusy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "1"})
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_route(request: Request) -> Response:
        """导出并下载会话审计包（json / html / md / bundle，支持任意历史会话）。"""
        if (
            not bindings.is_allowed(request)
            or request.headers.get("sec-fetch-site") == "cross-site"
            or ("origin" in request.headers and not bindings.same_origin(request))
        ):
            return PlainTextResponse("未登录", status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id") or request.query_params.get("session") or ""
            ).strip()
            sid = (
                bindings.resolve_session_id(raw_sid)
                if raw_sid
                else (await bindings.view_for(request)).session.id
            )
            from xsgent.app.audit import default_audit_filename, export_session_audit

            fmt = request.query_params.get("format", "html")
            if fmt not in ("json", "html", "md", "bundle"):
                raise HubError(f"不支持的格式：{fmt}")
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                raise HubError("非法脱敏档位")
            filename = default_audit_filename("SESSION", fmt)  # type: ignore[arg-type]
            from xsgent.app.audit.temp_lease import AuditTempLease

            temp = AuditTempLease()
            try:
                out_file = Path(temp.name) / filename
                await temp.run_worker(
                    export_session_audit,
                    hub.store,
                    sid,
                    fmt=fmt,  # type: ignore[arg-type]
                    out_path=out_file,
                    profile=profile,  # type: ignore[arg-type]
                    stats_only=True,
                )
                media = {
                    "json": "application/json",
                    "html": "text/html",
                    "md": "text/markdown",
                    "bundle": "application/gzip",
                }[fmt]
                return _PrivateDownload(
                    out_file,
                    media_type=media,
                    filename=filename,
                    headers={"cache-control": "no-store", "x-content-type-options": "nosniff"},
                    cleanup=temp.cleanup,
                )
            except BaseException:
                temp.cleanup()
                raise
        except FileNotFoundError:
            return PlainTextResponse("会话不存在", status_code=404)
        except (ExportSelectionError, ExportLimitError, RedactConfigError, *user_errors):
            return PlainTextResponse("无法安全导出", status_code=400)

    from xsgent.app.audit.archive_store import AuditArchiveStore
    from xsgent.app.audit.redact import (
        KeywordRule,
        RedactConfigError,
        RedactionSession,
        RedactReport,
        RedactRevisionConflictError,
        RedactRulesConfig,
        load_redact_rules_config,
        redact_text_detailed,
        save_redact_rules_config,
    )
    from xsgent.app.audit.scoped_export import (
        VALID_EXPORT_SECTIONS,
        ExportCancelledError,
        ExportLimitError,
        ExportSelection,
        ExportSelectionError,
        build_scoped_export_bundle,
        preview_export_selection,
    )

    archives = AuditArchiveStore()
    archive_in_use: set[str] = set()
    background_id: str | None = None
    background_cancel: threading.Event | None = None
    background_result: dict[str, Any] | None = None
    redact_op_cache: dict[str, tuple[str, dict[str, Any]]] = {}
    # A single per-instance approved file; no raw temporary data, bounded disk
    # and no regeneration on download. Even another HTTP client must possess
    # the high-entropy handle and still pass current auth/same-origin checks.
    preview_cache: dict[str, tuple[float, dict[str, Any], str, dict[str, str]]] = {}
    pending: dict[str, Any] | None = None
    export_busy = False
    # A single authenticated export at a time, with a per-request random
    # progress capability. Worker updates contain counters only, never source IDs.
    progress_lock = threading.Lock()
    active_progress: dict[str, Any] | None = None
    plan_ttl = 120.0
    common_headers = {"cache-control": "no-store", "x-content-type-options": "nosniff"}

    def _stale() -> JSONResponse:
        return JSONResponse(
            {"error": "范围或规则已变化，请重新预审", "code": "EXPORT_STALE"},
            status_code=409,
            headers=common_headers,
        )

    def _limit_exceeded(exc: ExportLimitError) -> JSONResponse:
        # Only render a fixed public vocabulary; never echo internal exceptions,
        # file paths, session identifiers, or user-supplied values.
        messages = {
            "MAX_SESSIONS_EXCEEDED": "已到达本次显式会话数预算，请调整预算。",
            "MAX_READ_BYTES_EXCEEDED": "已到达本次显式读取预算，请调整预算。",
            "MAX_ZIP_BYTES_EXCEEDED": "已到达本次显式输出大小预算，请调整预算。",
            "DEADLINE_EXCEEDED": "已到达本次显式处理时间预算，请调整预算。",
            "SESSION_DEPTH_EXCEEDED": "会话事件嵌套结构异常，无法安全读取。",
            "SESSION_LINE_TOO_LARGE": "会话事件超过调用者指定的读取预算。",
        }
        return JSONResponse(
            {
                "error": messages.get(exc.code, "导出资源或日志结构异常，请检查日志后重试。"),
                "code": exc.code,
            },
            status_code=413,
            headers=common_headers,
        )

    def _busy() -> JSONResponse:
        return JSONResponse(
            {"error": "已有导出正在进行", "code": "EXPORT_BUSY"},
            status_code=429,
            headers=common_headers,
        )

    def _clear_pending() -> None:
        nonlocal pending
        old, pending = pending, None
        if old is not None:
            old["temp"].cleanup()

    def _expire_plan(plan_id: str) -> None:
        if pending is not None and pending["planId"] == plan_id:
            _clear_pending()

    def _start_export_progress(payload: dict[str, Any]) -> Callable[[str, int, int], None] | None:
        nonlocal active_progress
        progress_id = payload.get("progressId")
        if progress_id is None:
            return None
        if (
            not isinstance(progress_id, str)
            or len(progress_id) != 32
            or any(ch not in "0123456789abcdef" for ch in progress_id)
        ):
            raise ExportSelectionError("非法的进度标识")
        with progress_lock:
            active_progress = {
                "progressId": progress_id,
                "phase": "starting",
                "processed": 0,
                "total": 0,
            }

        def update(phase: str, processed: int, total: int) -> None:
            nonlocal active_progress
            with progress_lock:
                if active_progress is not None and active_progress["progressId"] == progress_id:
                    active_progress = {
                        "progressId": progress_id,
                        "phase": phase,
                        "processed": processed,
                        "total": total,
                    }

        return update

    def _clear_progress() -> None:
        nonlocal active_progress
        with progress_lock:
            active_progress = None

    async def audit_export_progress_route(request: Request) -> Response:
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401, headers=common_headers)
        try:
            payload = await bindings.read_json_body(request)
            if set(payload) != {"progressId"} or not isinstance(payload["progressId"], str):
                return JSONResponse(
                    {"error": "进度请求无效"}, status_code=400, headers=common_headers
                )
            with progress_lock:
                snapshot = (
                    dict(active_progress)
                    if (
                        active_progress is not None
                        and secrets.compare_digest(
                            active_progress["progressId"], payload["progressId"]
                        )
                    )
                    else None
                )
            requested_id = payload["progressId"]
            if background_result is not None and background_result["progressId"] == requested_id:
                return JSONResponse(background_result, headers=common_headers)
            if snapshot is not None:
                if background_id == requested_id:
                    snapshot["state"] = (
                        "cancelling"
                        if background_cancel and background_cancel.is_set()
                        else "running"
                    )
                return JSONResponse(snapshot, headers=common_headers)
            # The server may have restarted after atomic archive publication.
            # A completed archive is a durable receipt; partial work is not.
            try:
                archived = await asyncio.to_thread(archives.get, requested_id)
            except (OSError, ValueError, TypeError):
                archived = None
            if archived is not None:
                return JSONResponse(
                    {
                        "progressId": requested_id,
                        "state": "ready",
                        "result": archives.receipt(archived),
                    },
                    headers=common_headers,
                )
            return JSONResponse(
                {"error": "导出任务不存在或已中断", "code": "EXPORT_JOB_GONE"},
                status_code=404,
                headers=common_headers,
            )
        except (ValueError, TypeError, *user_errors):
            return JSONResponse({"error": "进度请求无效"}, status_code=400, headers=common_headers)

    def _parse_export_selection(payload: dict[str, Any]) -> ExportSelection:
        supported = {
            "from",
            "to",
            "time_from",
            "time_to",
            "timezone",
            "tz",
            "session_ids",
            "workspaces",
            "models",
            "archetypes",
            "include_archived",
            "include_subagents",
            "include_cost",
            "include_sections",
            "content_mode",
            "redact_profile",
            "profile",
            "adhoc_keywords",
            "text_session_ids",
            "previewId",
            "progressId",
            "select_all",
            "text_select_all",
        }
        if set(payload) - supported:
            raise ExportSelectionError("未知导出字段")
        profile = payload.get("redact_profile") or payload.get("profile") or "strict"
        mode = payload.get("content_mode") or "stats_only"
        if profile not in ("standard", "strict") or mode not in ("stats_only", "full_text"):
            raise ExportSelectionError("不支持的脱敏档位或内容模式")

        def strings(key: str, limit: int | None = None) -> list[str] | None:
            val = payload.get(key)
            if val is None:
                return None
            if (
                not isinstance(val, list)
                or (limit is not None and len(val) > limit)
                or any(not isinstance(x, str) or not x.strip() for x in val)
            ):
                raise ExportSelectionError("非法的导出筛选集合")
            return val

        def flag(key: str, default: bool) -> bool:
            value = payload.get(key, default)
            if type(value) is not bool:
                raise ExportSelectionError("非法的导出筛选标志")
            return value

        sections = strings("include_sections", limit=8)
        if sections is not None and any(sec not in VALID_EXPORT_SECTIONS for sec in sections):
            raise ExportSelectionError("不支持的导出模块")
        return ExportSelection(
            time_from=payload.get("from") or payload.get("time_from"),
            time_to=payload.get("to") or payload.get("time_to"),
            timezone_name=str(payload.get("timezone") or payload.get("tz") or "UTC"),
            session_ids=strings("session_ids"),
            workspaces=strings("workspaces"),
            models=strings("models"),
            archetypes=strings("archetypes"),
            include_archived=flag("include_archived", True),
            include_subagents=flag("include_subagents", False),
            include_cost=flag("include_cost", False),
            include_sections=tuple(sections) if sections is not None else None,
            content_mode=mode,
            redact_profile=profile,
            adhoc_keywords=strings("adhoc_keywords", 100) or [],
            text_session_ids=strings("text_session_ids"),
        )

    def _filters(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            k: v
            for k, v in payload.items()
            if k
            not in {
                "previewId",
                "progressId",
                "select_all",
                "text_select_all",
                "session_ids",
                "text_session_ids",
                "content_mode",
                "include_cost",
                "include_sections",
                "adhoc_keywords",
                "redact_profile",
                "profile",
            }
        }

    async def audit_export_preview_route(request: Request) -> Response:
        nonlocal export_busy
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if export_busy:
            return _busy()
        export_busy = True
        try:
            payload = await bindings.read_json_body(request)
            selection = _parse_export_selection(payload)
            if "select_all" in payload or "text_select_all" in payload:
                raise ExportSelectionError("预览阶段不可提交全选标志")
            progress = _start_export_progress(payload)
            # Preview is candidate discovery only, content authorization comes later.
            selection.content_mode = "stats_only"
            selection.text_session_ids = None
            selection.include_sections = None
            cfg = await asyncio.to_thread(load_redact_rules_config)
            result = await asyncio.to_thread(
                preview_export_selection,
                hub.store,
                selection,
                truncate_discovery=True,
                progress=progress,
            )
            if (await asyncio.to_thread(load_redact_rules_config)).revision != cfg.revision:
                return _stale()
            now = time.monotonic()
            for key, val in list(preview_cache.items()):
                if val[0] <= now:
                    preview_cache.pop(key, None)
            while len(preview_cache) >= 8:
                preview_cache.pop(next(iter(preview_cache)))
            preview_id = secrets.token_urlsafe(32)
            preview_cache[preview_id] = (
                now + plan_ttl,
                _filters(payload),
                cfg.revision,
                {c.session_id: c.file_fingerprint for c in result.sessions},
            )
            data = result.to_dict()
            data.pop("selection_fingerprint", None)
            data["previewId"] = preview_id
            data["rulesRevision"] = cfg.revision
            return JSONResponse(data, headers=common_headers)
        except ExportLimitError as exc:
            return _limit_exceeded(exc)
        except (ExportSelectionError, RedactConfigError, *user_errors):
            return JSONResponse(
                {"error": "筛选或脱敏规则无效"}, status_code=400, headers=common_headers
            )
        finally:
            _clear_progress()
            export_busy = False

    async def _prepare_export(
        payload: dict[str, Any],
        *,
        archive_id: str | None = None,
        cancel: threading.Event | None = None,
    ) -> Response:
        nonlocal pending
        temp = None
        try:
            selection = _parse_export_selection(payload)
            preview_id = payload.get("previewId")
            frozen = preview_cache.get(preview_id) if isinstance(preview_id, str) else None
            if not frozen or frozen[0] <= time.monotonic() or frozen[1] != _filters(payload):
                return _stale()
            select_all = payload.get("select_all", False)
            text_select_all = payload.get("text_select_all", False)
            if (
                type(select_all) is not bool
                or type(text_select_all) is not bool
                or (select_all and selection.session_ids is not None)
                or (text_select_all and selection.text_session_ids is not None)
                or (text_select_all and selection.content_mode != "full_text")
            ):
                raise ExportSelectionError("非法的全选标志")
            # A compact all-selection refers ONLY to the frozen candidate set,
            # never to newly discovered sessions.
            if select_all:
                selection.session_ids = list(frozen[3])
            ids = selection.session_ids or []
            if text_select_all:
                selection.text_session_ids = list(ids)
            if not ids or len(ids) != len(set(ids)) or not set(ids) <= frozen[3].keys():
                return JSONResponse(
                    {"error": "请明确勾选预览中的会话"}, status_code=400, headers=common_headers
                )
            if selection.content_mode == "full_text":
                text_ids = selection.text_session_ids
                if (
                    not text_ids
                    or len(text_ids) != len(set(text_ids))
                    or not set(text_ids) <= set(ids)
                ):
                    return JSONResponse(
                        {"error": "全文导出必须明确勾选至少一个已选会话"},
                        status_code=400,
                        headers=common_headers,
                    )
            progress = _start_export_progress(payload)
            cfg = await asyncio.to_thread(load_redact_rules_config)
            if cfg.revision != frozen[2]:
                return _stale()
            # Save only the final redacted ZIP, never source content, then serve
            # that same file if the owner explicitly confirms download.
            _clear_pending()
            from xsgent.app.audit.temp_lease import AuditTempLease

            temp = AuditTempLease()
            output = Path(temp.name) / "audit.zip"
            prices = (
                await asyncio.to_thread(effective_model_prices, hub.settings)
                if selection.include_cost
                else {}
            )
            try:
                result = await temp.run_worker(
                    build_scoped_export_bundle,
                    hub.store,
                    selection,
                    out_path=output,
                    rules_config=cfg,
                    prices=prices,
                    expected_sources={sid: frozen[3][sid] for sid in ids},
                    progress=progress,
                    cancelled=cancel.is_set if cancel is not None else None,
                    on_cancel=cancel.set if cancel is not None else None,
                )
            except ExportSelectionError:
                return _stale()
            if (await asyncio.to_thread(load_redact_rules_config)).revision != cfg.revision:
                return _stale()
            if archive_id is not None:
                if cancel is not None and cancel.is_set():
                    raise ExportCancelledError()
                if progress is not None:
                    progress("committing", result.session_count, result.session_count)
                meta = await temp.run_worker(
                    archives.publish,
                    archive_id,
                    output,
                    content_mode=selection.content_mode,
                    redact_profile=selection.redact_profile,
                    session_count=result.session_count,
                    hits=int(result.redaction.get("hits", 0)),
                    rules_revision=cfg.revision,
                )
                return JSONResponse(archives.receipt(meta), headers=common_headers)
            plan_id = secrets.token_urlsafe(32)
            pending = {
                "planId": plan_id,
                "expires": time.monotonic() + plan_ttl,
                "revision": cfg.revision,
                "temp": temp,
                "path": output,
                "text": selection.content_mode == "full_text",
                "count": result.session_count,
            }
            temp = None
            asyncio.get_running_loop().call_later(plan_ttl, _expire_plan, plan_id)
            return JSONResponse(
                {
                    "planId": plan_id,
                    "expiresIn": int(plan_ttl),
                    "dry_run": True,
                    "session_count": result.session_count,
                    "estimated_bytes": output.stat().st_size,
                    "content_mode": selection.content_mode,
                    "redaction": result.redaction,
                    "warnings": result.warnings,
                },
                headers=common_headers,
            )
        except ExportCancelledError:
            return JSONResponse(
                {"error": "已取消导出，过程文件已清理", "code": "EXPORT_CANCELLED"},
                status_code=409,
                headers=common_headers,
            )
        except ExportLimitError as exc:
            return _limit_exceeded(exc)
        except OSError as exc:
            full = exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
            return JSONResponse(
                {
                    "error": "存储空间不足，导出未完成"
                    if full
                    else "无法保存导出文件，请检查存储权限",
                    "code": "EXPORT_STORAGE",
                },
                status_code=507 if full else 500,
                headers=common_headers,
            )
        except (ExportSelectionError, RedactConfigError, *user_errors):
            return JSONResponse(
                {"error": "无法安全生成导出包"}, status_code=400, headers=common_headers
            )
        finally:
            if temp is not None:
                temp.cleanup()
            _clear_progress()

    async def audit_export_dry_run_route(request: Request) -> Response:
        nonlocal export_busy
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if export_busy:
            return _busy()
        export_busy = True
        try:
            return await _prepare_export(await bindings.read_json_body(request))
        except (ValueError, *user_errors):
            return JSONResponse(
                {"error": "无法安全生成导出包"}, status_code=400, headers=common_headers
            )
        finally:
            export_busy = False

    async def audit_export_job_route(request: Request) -> Response:
        nonlocal export_busy, background_id, background_cancel, background_result
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if export_busy:
            return _busy()
        export_busy = True
        handed_off = False
        try:
            payload = await bindings.read_json_body(request)
            _parse_export_selection(payload)
            progress_id = payload.get("progressId")
            if progress_id is None:
                raise ExportSelectionError("缺少任务标识")
            # Validate the capability before using it as an archive directory.
            _start_export_progress(payload)
            if await asyncio.to_thread(archives.get, progress_id) is not None:
                return JSONResponse(
                    {"progressId": progress_id, "state": "ready"},
                    status_code=202,
                    headers=common_headers,
                )
            cancel = threading.Event()
            background_id = progress_id
            background_cancel = cancel
            background_result = None

            async def run() -> None:
                nonlocal export_busy, background_id, background_cancel, background_result
                try:
                    response = await _prepare_export(payload, archive_id=progress_id, cancel=cancel)
                    # All response bodies from the shared preparation path are
                    # fixed safe JSON; never persist the submitted payload.
                    result = json.loads(bytes(response.body))
                    if response.status_code == 200:
                        terminal = {"state": "ready", "result": result}
                    else:
                        terminal = {
                            "state": "cancelled"
                            if result.get("code") == "EXPORT_CANCELLED"
                            else "failed",
                            "error": result.get("error") or "导出未完成",
                        }
                    background_result = {"progressId": progress_id, **terminal}
                except asyncio.CancelledError:
                    cancel.set()
                    raise
                except Exception:
                    background_result = {
                        "progressId": progress_id,
                        "state": "failed",
                        "error": "导出未完成，请重试",
                    }
                finally:
                    _clear_progress()
                    background_id = None
                    background_cancel = None
                    export_busy = False

            hub._spawn(run(), "audit-export")
            handed_off = True
            return JSONResponse(
                {"progressId": progress_id, "state": "running"},
                status_code=202,
                headers=common_headers,
            )
        except (ValueError, OSError, *user_errors):
            return JSONResponse({"error": "无法开始导出"}, status_code=400, headers=common_headers)
        finally:
            if not handed_off:
                _clear_progress()
                export_busy = False

    async def audit_export_cancel_route(request: Request) -> Response:
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            if (
                set(payload) != {"progressId"}
                or payload.get("progressId") != background_id
                or background_cancel is None
            ):
                return JSONResponse({"error": "没有可取消的导出任务"}, status_code=404)
            with progress_lock:
                committing = (
                    active_progress is not None and active_progress.get("phase") == "committing"
                )
            if committing:
                return JSONResponse({"error": "正在原子保存档案，请等待完成"}, status_code=409)
            background_cancel.set()
            return JSONResponse({"state": "cancelling"}, headers=common_headers)
        except (ValueError, *user_errors):
            return JSONResponse({"error": "取消请求无效"}, status_code=400)

    async def audit_export_archives_route(request: Request) -> Response:
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            return JSONResponse(await asyncio.to_thread(archives.list), headers=common_headers)
        except (ValueError, OSError):
            return JSONResponse(
                {"error": "无法读取导出记录"}, status_code=500, headers=common_headers
            )

    async def audit_export_archive_download_route(request: Request) -> Response:
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        archive_id = None
        handed_off = False
        claimed = False
        access_fd: int | None = None
        try:
            payload = await bindings.read_json_body(request)
            if set(payload) - {"archiveId", "confirmText", "confirmOldRules"}:
                raise ValueError("invalid download")
            archive_id = payload.get("archiveId")
            if not isinstance(archive_id, str) or archive_id in archive_in_use:
                return JSONResponse({"error": "档案正在使用或标识无效"}, status_code=409)
            archive_in_use.add(archive_id)
            claimed = True
            # Nonblocking acquisition holds a cross-process shared lease until
            # the FileResponse finishes, preventing concurrent deletion.
            access_fd = archives.acquire_access(exclusive=False)
            meta = await asyncio.to_thread(archives.get, archive_id)
            if meta is None:
                return JSONResponse({"error": "档案不存在"}, status_code=404)
            if meta["content_mode"] == "full_text" and payload.get("confirmText") is not True:
                return JSONResponse({"error": "请确认全文导出风险"}, status_code=400)
            cfg = await asyncio.to_thread(load_redact_rules_config)
            if cfg.revision != meta["rulesRevision"] and payload.get("confirmOldRules") is not True:
                return JSONResponse(
                    {"error": "此档案使用旧脱敏规则，请从导出记录重新确认下载"}, status_code=409
                )
            path = await asyncio.to_thread(archives.verified_path, archive_id, meta)

            claimed_id = archive_id
            held_fd = access_fd

            def release() -> None:
                try:
                    os.close(held_fd)
                finally:
                    archive_in_use.discard(claimed_id)

            response = _PrivateDownload(
                path,
                media_type="application/zip",
                filename="xsgent-audit.zip",
                headers=common_headers,
                cleanup=release,
            )
            handed_off = True
            return response
        except BlockingIOError:
            return JSONResponse({"error": "档案正在清理，请稍后下载"}, status_code=409)
        except (ValueError, OSError, RedactConfigError, *user_errors):
            return JSONResponse({"error": "无法安全下载档案"}, status_code=400)
        finally:
            if not handed_off:
                if access_fd is not None:
                    os.close(access_fd)
                if claimed and isinstance(archive_id, str):
                    archive_in_use.discard(archive_id)

    async def audit_export_archive_delete_route(request: Request) -> Response:
        nonlocal background_result
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        archive_id = None
        claimed = False
        try:
            payload = await bindings.read_json_body(request)
            archive_id = payload.get("archiveId")
            if (
                set(payload) != {"archiveId", "confirmDelete"}
                or payload.get("confirmDelete") is not True
                or not isinstance(archive_id, str)
            ):
                return JSONResponse({"error": "请明确确认删除档案"}, status_code=400)
            if archive_id in archive_in_use:
                return JSONResponse({"error": "档案正在下载，请稍后删除"}, status_code=409)
            archive_in_use.add(archive_id)
            claimed = True
            removed = await asyncio.to_thread(archives.delete, archive_id)
            if not removed:
                return JSONResponse({"error": "档案不存在"}, status_code=404)
            if background_result and background_result.get("progressId") == archive_id:
                background_result = None
            return JSONResponse({"deleted": True}, headers=common_headers)
        except BlockingIOError:
            return JSONResponse({"error": "有档案正在下载，请稍后删除"}, status_code=409)
        except (ValueError, OSError, *user_errors):
            return JSONResponse({"error": "无法安全删除档案"}, status_code=400)
        finally:
            if claimed and isinstance(archive_id, str):
                archive_in_use.discard(archive_id)

    async def audit_export_bundle_route(request: Request) -> Response:
        nonlocal pending, export_busy
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if export_busy:
            return _busy()
        export_busy = True  # Claim the operation before reading a potentially streaming body.
        approved: dict[str, Any] | None = None
        handed_off = False
        try:
            payload = await bindings.read_json_body(request)
            if set(payload) - {"planId", "operationId", "confirmText"}:
                return _stale()
            if pending is None or pending["expires"] <= time.monotonic():
                _clear_pending()
                return _stale()
            if payload.get("planId") != pending["planId"]:
                return _stale()
            if pending["text"] and payload.get("confirmText") is not True:
                return JSONResponse(
                    {"error": "请确认全文导出风险"}, status_code=400, headers=common_headers
                )
            # Atomically claim the plan before any await so expiry callbacks cannot
            # remove the claimed temp file or race with rule recheck.
            approved = pending
            pending = None  # consume exactly once; no silent regeneration
            if (await asyncio.to_thread(load_redact_rules_config)).revision != approved["revision"]:
                return _stale()

            claimed = approved

            def release() -> None:
                nonlocal export_busy
                try:
                    claimed["temp"].cleanup()
                finally:
                    export_busy = False

            resp = _PrivateDownload(
                claimed["path"],
                media_type="application/zip",
                filename="xsgent-audit.zip",
                headers=common_headers,
                cleanup=release,
            )
            handed_off = True
            return resp
        except (RedactConfigError, *user_errors):
            return JSONResponse({"error": "无法安全下载"}, status_code=400, headers=common_headers)
        finally:
            if not handed_off:
                try:
                    if approved is not None:
                        approved["temp"].cleanup()
                finally:
                    export_busy = False

    async def audit_redact_rules_get_route(request: Request) -> Response:
        """读取当前自定义脱敏规则与版本号（44-C）。"""
        if (
            not bindings.is_allowed(request)
            or request.headers.get("sec-fetch-site") == "cross-site"
            or ("origin" in request.headers and not bindings.same_origin(request))
        ):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            cfg = await asyncio.to_thread(load_redact_rules_config, strict_fail=True)
            return JSONResponse(cfg.to_api_dict(), headers={"cache-control": "no-store"})
        except (RedactConfigError, *user_errors):
            return JSONResponse({"error": "脱敏规则无效"}, status_code=400, headers=common_headers)

    async def audit_redact_rules_put_route(request: Request) -> Response:
        """以 CAS + 幂等 operationId 原子保存自定义关键词脱敏规则（44-C）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            op_id = str(payload.get("operationId") or payload.get("operation_id") or "").strip()
            op_fingerprint = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if op_id and op_id in redact_op_cache:
                prior_fingerprint, prior_body = redact_op_cache[op_id]
                cfg = await asyncio.to_thread(load_redact_rules_config)
                if prior_fingerprint != op_fingerprint or cfg.revision != prior_body["revision"]:
                    return JSONResponse(
                        {"error": "操作版本冲突", "code": "REDACT_RULES_CONFLICT"},
                        status_code=409,
                        headers=common_headers,
                    )
                return JSONResponse(prior_body, headers=common_headers)

            if "legacy_regex_patterns" in payload or "patterns" in payload:
                return JSONResponse(
                    {"error": "Web 端仅支持字面量关键词规则，禁止提交正则表达式"},
                    status_code=400,
                )

            expected_rev = payload.get("expectedRevision")
            if expected_rev is None:
                expected_rev = payload.get("expected_revision")
            if not isinstance(expected_rev, str) or not expected_rev:
                raise RedactConfigError("必须提供 expectedRevision")
            expected_rev_str = expected_rev

            raw_profile = str(payload.get("default_profile") or "strict").strip().lower()
            if raw_profile not in ("standard", "strict"):
                raise RedactConfigError(f"非法的 default_profile：{raw_profile}")

            raw_builtins = payload.get("builtins")
            builtins_map = dict(raw_builtins) if isinstance(raw_builtins, dict) else {}

            raw_keywords = payload.get("keywords")
            if raw_keywords is None:
                raw_keywords = []
            if not isinstance(raw_keywords, list):
                raise RedactConfigError("keywords 必须是数组")

            kw_list: list[KeywordRule] = []
            for idx, item in enumerate(raw_keywords, 1):
                if isinstance(item, str):
                    term = item.strip()
                    if not term:
                        raise RedactConfigError(f"keywords[{idx - 1}] 不能为空")
                    kw_list.append(KeywordRule(id=f"kw_{idx}", term=term))
                elif isinstance(item, dict):
                    term = str(item.get("term") or "").strip()
                    if not term:
                        raise RedactConfigError(f"keywords[{idx - 1}].term 不能为空")
                    rep = item.get("replacement")
                    rep_str = str(rep).strip() if isinstance(rep, str) and rep.strip() else None
                    kw_list.append(
                        KeywordRule(
                            id=str(item.get("id") or f"kw_{idx}").strip(),
                            term=term,
                            replacement=rep_str,
                            case_sensitive=bool(item.get("case_sensitive", False)),
                            word_boundary=bool(item.get("word_boundary", False)),
                            enabled=bool(item.get("enabled", True)),
                            note=str(item.get("note") or "").strip(),
                        )
                    )
                else:
                    raise RedactConfigError(f"keywords[{idx - 1}] 格式非法")

            raw_alias_scope = str(payload.get("alias_scope") or "per_export").strip().lower()
            if raw_alias_scope not in ("per_export", "recipient_scope"):
                raise RedactConfigError(f"非法的 alias_scope：{raw_alias_scope}")
            raw_recipient_scope_id = str(payload.get("recipient_scope_id") or "").strip()
            mask_project_titles = bool(payload.get("mask_project_titles", True))
            new_cfg = RedactRulesConfig(
                schema_version=2,
                default_profile=raw_profile,  # type: ignore[arg-type]
                builtins=builtins_map,
                keywords=kw_list,
                alias_scope=raw_alias_scope,  # type: ignore[arg-type]
                recipient_scope_id=raw_recipient_scope_id,
                mask_project_titles=mask_project_titles,
            )
            saved = await asyncio.to_thread(
                save_redact_rules_config,
                new_cfg,
                expected_revision=expected_rev_str,
                preserve_legacy_regex=True,
            )
            audit_cache.invalidate_prefix("audit:")
            resp_body = saved.to_api_dict()
            if op_id:
                if len(redact_op_cache) >= 128:
                    redact_op_cache.pop(next(iter(redact_op_cache)))
                redact_op_cache[op_id] = (op_fingerprint, resp_body)
            return JSONResponse(resp_body, headers={"cache-control": "no-store"})
        except RedactRevisionConflictError as exc:
            return JSONResponse(
                {
                    "error": str(exc),
                    "code": "REDACT_RULES_CONFLICT",
                    "expectedRevision": exc.expected_revision,
                    "currentRevision": exc.current_revision,
                },
                status_code=409,
                headers={"cache-control": "no-store"},
            )
        except (RedactConfigError, *user_errors):
            return JSONResponse({"error": "脱敏规则无效"}, status_code=400, headers=common_headers)

    async def audit_redact_rules_test_route(request: Request) -> Response:
        """在内存中试跑自定义脱敏规则，不修改磁盘配置（44-C）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            sample = str(payload.get("sample") or payload.get("text") or "")
            if len(sample) > 8192:
                raise RedactConfigError("试测文本超限")
            raw_profile = str(payload.get("profile") or "strict").strip().lower()
            if raw_profile not in ("standard", "strict"):
                raise RedactConfigError(f"非法的 profile：{raw_profile}")

            def _run_test() -> dict[str, Any]:
                base_cfg = load_redact_rules_config(strict_fail=True)
                kw_list = list(base_cfg.keywords)
                if "keywords" in payload and isinstance(payload["keywords"], list):
                    kw_list = []
                    for idx, item in enumerate(payload["keywords"], 1):
                        if isinstance(item, str) and item.strip():
                            kw_list.append(KeywordRule(id=f"test_{idx}", term=item.strip()))
                        elif isinstance(item, dict) and str(item.get("term") or "").strip():
                            rep = item.get("replacement")
                            kw_list.append(
                                KeywordRule(
                                    id=str(item.get("id") or f"test_{idx}"),
                                    term=str(item["term"]).strip(),
                                    replacement=str(rep).strip()
                                    if isinstance(rep, str) and rep.strip()
                                    else None,
                                    case_sensitive=bool(item.get("case_sensitive", False)),
                                    word_boundary=bool(item.get("word_boundary", False)),
                                    enabled=bool(item.get("enabled", True)),
                                )
                            )
                builtins_map = (
                    {**base_cfg.builtins, **payload["builtins"], "secrets": True}
                    if isinstance(payload.get("builtins"), dict)
                    else dict(base_cfg.builtins)
                )
                raw_alias_scope = (
                    str(payload.get("alias_scope") or base_cfg.alias_scope or "per_export")
                    .strip()
                    .lower()
                )
                if raw_alias_scope not in ("per_export", "recipient_scope"):
                    raise RedactConfigError(f"非法的 alias_scope：{raw_alias_scope}")
                mask_project_titles = bool(
                    payload.get("mask_project_titles", base_cfg.mask_project_titles)
                )
                test_cfg = RedactRulesConfig(
                    schema_version=2,
                    default_profile=base_cfg.default_profile,
                    builtins=builtins_map,
                    keywords=kw_list,
                    legacy_regex_patterns=list(base_cfg.legacy_regex_patterns),
                    alias_scope=raw_alias_scope,  # type: ignore[arg-type]
                    recipient_scope_id=str(
                        payload.get("recipient_scope_id") or base_cfg.recipient_scope_id or ""
                    ).strip(),
                    mask_project_titles=mask_project_titles,
                )
                adhoc = [
                    str(x).strip() for x in (payload.get("adhoc_keywords") or []) if str(x).strip()
                ]
                ws_list: list[str] = []
                if isinstance(payload.get("workspaces"), list):
                    ws_list.extend(str(w).strip() for w in payload["workspaces"] if str(w).strip())
                if not ws_list:
                    from xsgent.app.preferences import load_known_workspaces

                    for item in load_known_workspaces():
                        ws_val = str(item.get("workspace") or item.get("place") or "").strip()
                        if ws_val:
                            ws_list.append(ws_val)
                extra_projects: list[str] = []
                if isinstance(payload.get("project_titles"), list):
                    extra_projects = [
                        str(t).strip() for t in payload["project_titles"] if str(t).strip()
                    ]
                red_session = RedactionSession(
                    profile=raw_profile,  # type: ignore[arg-type]
                    config=test_cfg,
                    workspaces=ws_list,
                    project_titles=extra_projects,
                    adhoc_keywords=adhoc,
                )
                rep = RedactReport(profile=raw_profile)  # type: ignore[arg-type]
                result = redact_text_detailed(
                    sample,
                    profile=raw_profile,  # type: ignore[arg-type]
                    report=rep,
                    location="$.sample",
                    session=red_session,
                )
                # 组装结构化分段与右侧卡片（L1 凭据绝不暴露原文、首字符、长度或去重数）
                cards_by_id: dict[str, dict[str, Any]] = {}
                segments_out: list[dict[str, Any]] = []
                for seg in result.segments:
                    card_id: str | None = None
                    category = canonical_redaction_category(seg.category) or ""
                    if seg.kind == "alias":
                        card_id = f"alias:{seg.text}"
                        if card_id not in cards_by_id:
                            # Never return an original prefix or length, even
                            # for a caller-supplied Project/keyword test case.
                            masked_hint = "•••" if category in ("custom_keyword", "project") else ""
                            cards_by_id[card_id] = {
                                "id": card_id,
                                "kind": "alias",
                                "alias": seg.text,
                                "category": category,
                                "source": seg.source,
                                "count": 0,
                                "locations": ["$.sample"],
                                "masked_hint": masked_hint,
                            }
                        cards_by_id[card_id]["count"] += 1
                    elif seg.kind == "irreversible":
                        card_id = f"secret:{category or 'other'}"
                        if card_id not in cards_by_id:
                            cards_by_id[card_id] = {
                                "id": card_id,
                                "kind": "irreversible",
                                "placeholder": seg.text,
                                "category": category,
                                "source": "builtin",
                                "count": 0,
                                "locations": ["$.sample"],
                            }
                        cards_by_id[card_id]["count"] += 1
                    segments_out.append(
                        {
                            "kind": seg.kind,
                            "text": seg.text,
                            "category": category,
                            "source": seg.source,
                            "orig_start": seg.orig_start,
                            "orig_end": seg.orig_end,
                            "red_start": seg.red_start,
                            "red_end": seg.red_end,
                            "card_id": card_id,
                        }
                    )
                report = rep.to_dict()
                report["by_kind"] = project_redaction_counts(rep.by_kind)
                report["sample_locations"] = [
                    {"kind": category, "count": row["count"], "path": "$.sample"}
                    for row in rep.locations[:20]
                    if (category := canonical_redaction_category(row["kind"])) is not None
                ]
                return {
                    "redacted_text": result.text,
                    "redaction": report,
                    "segments": segments_out,
                    "cards": list(cards_by_id.values()),
                    "counts": project_redaction_counts(result.counts),
                    "revision": base_cfg.revision,
                    "alias_scope": test_cfg.alias_scope,
                    "mask_project_titles": test_cfg.mask_project_titles,
                    "project_count": len(red_session.project_titles),
                }

            out = await asyncio.to_thread(_run_test)
            return JSONResponse(out, headers={"cache-control": "no-store"})
        except (RedactConfigError, *user_errors):
            return JSONResponse({"error": "脱敏规则无效"}, status_code=400, headers=common_headers)

    return [
        Route("/api/audit/data", audit_data),
        Route("/api/audit/multi", audit_multi_data),
        Route("/api/audit/choices", audit_choices_data),
        Route("/api/audit/traces", audit_traces_data),
        Route("/api/audit/compare", audit_compare_data),
        Route("/api/audit/review", audit_review_route, methods=["POST"]),
        Route("/api/audit/to-eval", audit_to_eval_route, methods=["POST"]),
        Route("/api/audit/export", audit_export_route),
        Route("/api/audit/export/preview", audit_export_preview_route, methods=["POST"]),
        Route("/api/audit/export/dry-run", audit_export_dry_run_route, methods=["POST"]),
        Route("/api/audit/export/progress", audit_export_progress_route, methods=["POST"]),
        Route("/api/audit/export/job", audit_export_job_route, methods=["POST"]),
        Route("/api/audit/export/cancel", audit_export_cancel_route, methods=["POST"]),
        Route("/api/audit/export/archives", audit_export_archives_route, methods=["POST"]),
        Route(
            "/api/audit/export/archive/download",
            audit_export_archive_download_route,
            methods=["POST"],
        ),
        Route(
            "/api/audit/export/archive/delete", audit_export_archive_delete_route, methods=["POST"]
        ),
        Route("/api/audit/export/bundle", audit_export_bundle_route, methods=["POST"]),
        Route("/api/audit/redact-rules", audit_redact_rules_get_route, methods=["GET"]),
        Route("/api/audit/redact-rules", audit_redact_rules_put_route, methods=["PUT"]),
        Route("/api/audit/redact-rules/test", audit_redact_rules_test_route, methods=["POST"]),
    ]
