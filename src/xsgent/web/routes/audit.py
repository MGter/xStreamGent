"""审计相关 HTTP 路由分组（0037 PR3：最小绑定、统一鉴权与来源校验，零全局 Hub）。"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from xsgent.web.hub import Hub, HubError, View
from xsgent.web.read_cache import (
    sessions_dir_fingerprint,
    single_session_fingerprint,
)

ALLOWED_REVIEW_VERDICTS = frozenset(
    {"approved", "flagged", "actionable", "resolved", "reopened"}
)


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
            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = single_session_fingerprint(hub.store.directory, sid)

            async def _compute_single() -> dict[str, Any]:
                def _work() -> dict[str, Any]:
                    doc, _ = prepare_export_audit(
                        hub.store,
                        sid,
                        profile=profile,  # type: ignore[arg-type]
                    )
                    doc["view_model"] = build_audit_view_model(doc)
                    return doc

                return await asyncio.to_thread(_work)

            audit_doc = await audit_cache.get_or_compute(
                f"audit:single:{sid}:{profile}",
                fp,
                _compute_single,
                force_refresh=force_refresh,
            )
            return JSONResponse(audit_doc)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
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

            def _build() -> dict[str, Any]:
                raw = build_multi_session_audit(
                    hub.store,
                    since_days=days,
                    archetype=archetype,
                    include_benign_cmds=include_benign,
                )
                cleaned, _ = redact_audit_payload(
                    raw,
                    profile=profile,  # type: ignore[arg-type]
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
            cache_key = f"audit:multi:{since}:{archetype or ''}:{profile}:{int(include_benign)}"
            multi = await audit_cache.get_or_compute(
                cache_key,
                fp,
                lambda: asyncio.to_thread(_build),
                force_refresh=force_refresh,
            )
            return JSONResponse(multi)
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
                load_global_trace,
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
                    scoped_global = [
                        ev
                        for ev in load_global_trace(since_days=None)
                        if str(ev.get("session_id") or "") == session_id
                    ]
                    return build_lifecycle_traces_audit(
                        session_events=sess_events,
                        choice_events=load_choice_history(days=None, session_id=session_id),
                        global_events=scoped_global,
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
                f"{from_version}:{to_version}:{since}:{model}:{archetype}:{profile}"
            )
            report = await audit_cache.get_or_compute(
                compare_key,
                fp,
                lambda: asyncio.to_thread(_build_compare),
                force_refresh=force_refresh,
            )
            return JSONResponse(report)
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_route(request: Request) -> Response:
        """导出并下载会话审计包（json / html / md / bundle，支持任意历史会话）。"""
        if not bindings.is_allowed(request):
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
                profile = "standard"
            filename = default_audit_filename(sid, fmt)  # type: ignore[arg-type]
            with tempfile.TemporaryDirectory(prefix="xsgent-audit-") as tmp:
                out_file = Path(tmp) / filename
                await asyncio.to_thread(
                    export_session_audit,
                    hub.store,
                    sid,
                    fmt=fmt,  # type: ignore[arg-type]
                    out_path=out_file,
                    profile=profile,  # type: ignore[arg-type]
                )
                data = out_file.read_bytes()
            media = {
                "json": "application/json; charset=utf-8",
                "html": "text/html; charset=utf-8",
                "md": "text/markdown; charset=utf-8",
                "bundle": "application/gzip",
            }[fmt]
            disposition = f"attachment; filename*=utf-8''{quote(filename, safe='')}"
            return Response(data, media_type=media, headers={"content-disposition": disposition})
        except FileNotFoundError as exc:
            return PlainTextResponse(str(exc), status_code=404)
        except user_errors as exc:
            return PlainTextResponse(str(exc), status_code=400)

    return [
        Route("/api/audit/data", audit_data),
        Route("/api/audit/multi", audit_multi_data),
        Route("/api/audit/choices", audit_choices_data),
        Route("/api/audit/traces", audit_traces_data),
        Route("/api/audit/compare", audit_compare_data),
        Route("/api/audit/review", audit_review_route, methods=["POST"]),
        Route("/api/audit/to-eval", audit_to_eval_route, methods=["POST"]),
        Route("/api/audit/export", audit_export_route),
    ]
