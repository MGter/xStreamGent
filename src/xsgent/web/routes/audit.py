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

    from xsgent.app.audit.redact import (
        KeywordRule,
        RedactConfigError,
        RedactionSession,
        RedactReport,
        RedactRevisionConflictError,
        RedactRulesConfig,
        load_redact_rules_config,
        redact_text,
        save_redact_rules_config,
    )
    from xsgent.app.audit.scoped_export import (
        ExportLimitError,
        ExportSelection,
        ExportSelectionError,
        build_scoped_export_bundle,
        dry_run_scoped_export,
        preview_export_selection,
    )

    # 44-C: 脱敏规则保存幂等缓存（按 operationId 去重，最多保留 128 条）
    redact_op_cache: dict[str, dict[str, Any]] = {}

    def _parse_export_selection(payload: dict[str, Any]) -> Any:
        raw_profile = (
            str(payload.get("redact_profile") or payload.get("profile") or "strict").strip().lower()
        )
        if raw_profile not in ("standard", "strict"):
            raise ExportSelectionError(
                f"Web 导出仅允许 standard 或 strict 脱敏档位，拒绝：{raw_profile}"
            )
        raw_mode = str(payload.get("content_mode") or "stats_only").strip().lower()
        if raw_mode not in ("stats_only", "full_text"):
            raise ExportSelectionError(f"非法的 content_mode：{raw_mode}")

        def _str_list(key: str) -> list[str] | None:
            val = payload.get(key)
            if val is None:
                return None
            if not isinstance(val, list):
                raise ExportSelectionError(f"{key} 必须是字符串数组")
            return [str(x).strip() for x in val if str(x).strip()]

        adhoc_raw = payload.get("adhoc_keywords") or []
        if not isinstance(adhoc_raw, list):
            raise ExportSelectionError("adhoc_keywords 必须是字符串数组")
        adhoc = [str(x).strip() for x in adhoc_raw if str(x).strip()]

        return ExportSelection(
            time_from=payload.get("from") or payload.get("time_from"),
            time_to=payload.get("to") or payload.get("time_to"),
            timezone_name=str(payload.get("timezone") or payload.get("tz") or "UTC"),
            session_ids=_str_list("session_ids"),
            workspaces=_str_list("workspaces"),
            models=_str_list("models"),
            archetypes=_str_list("archetypes"),
            include_archived=bool(payload.get("include_archived", True)),
            include_subagents=bool(payload.get("include_subagents", False)),
            content_mode=raw_mode,  # type: ignore[arg-type]
            redact_profile=raw_profile,  # type: ignore[arg-type]
            adhoc_keywords=adhoc,
            allow_unredacted=False,
        )

    async def audit_export_preview_route(request: Request) -> Response:
        """阶段一：按时间窗与多维筛选预览待导出会话列表与层级统计（44-B）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            selection = _parse_export_selection(payload)
            result = await asyncio.to_thread(preview_export_selection, hub.store, selection)
            return JSONResponse(result.to_dict(), headers={"cache-control": "no-store"})
        except ExportLimitError as exc:
            status = 408 if exc.code == "DEADLINE_EXCEEDED" else 413
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)
        except (ExportSelectionError, RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_dry_run_route(request: Request) -> Response:
        """阶段二干跑预审：统计脱敏命中与体量估算，不落盘、不输出明文（44-B）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            selection = _parse_export_selection(payload)
            result = await asyncio.to_thread(dry_run_scoped_export, hub.store, selection)
            return JSONResponse(result.to_dict(), headers={"cache-control": "no-store"})
        except ExportLimitError as exc:
            status = 408 if exc.code == "DEADLINE_EXCEEDED" else 413
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)
        except (ExportSelectionError, RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_bundle_route(request: Request) -> Response:
        """阶段二正式导出：生成分层 ZIP 审计包并下载（44-B）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            selection = _parse_export_selection(payload)
            if not selection.session_ids:
                raise ExportSelectionError("请明确勾选需要导出的会话")
            result = await asyncio.to_thread(
                build_scoped_export_bundle,
                hub.store,
                selection,
                return_bytes=True,
            )
            data = result.zip_bytes or b""
            disposition = f"attachment; filename*=utf-8''{quote(result.filename, safe='')}"
            return Response(
                data,
                media_type="application/zip",
                headers={
                    "content-disposition": disposition,
                    "cache-control": "no-store",
                    "x-export-sessions": str(result.session_count),
                    "x-redaction-hits": str(result.redaction.get("hits", 0)),
                },
            )
        except ExportLimitError as exc:
            status = 408 if exc.code == "DEADLINE_EXCEEDED" else 413
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)
        except (ExportSelectionError, RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_redact_rules_get_route(request: Request) -> Response:
        """读取当前自定义脱敏规则与版本号（44-C）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            cfg = await asyncio.to_thread(load_redact_rules_config, strict_fail=True)
            return JSONResponse(cfg.to_api_dict(), headers={"cache-control": "no-store"})
        except (RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_redact_rules_put_route(request: Request) -> Response:
        """以 CAS + 幂等 operationId 原子保存自定义关键词脱敏规则（44-C）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            op_id = str(payload.get("operationId") or payload.get("operation_id") or "").strip()
            if op_id and op_id in redact_op_cache:
                return JSONResponse(
                    redact_op_cache[op_id],
                    headers={"cache-control": "no-store"},
                )

            if "legacy_regex_patterns" in payload or "patterns" in payload:
                return JSONResponse(
                    {"error": "Web 端仅支持字面量关键词规则，禁止提交正则表达式"},
                    status_code=400,
                )

            expected_rev = payload.get("expectedRevision")
            if expected_rev is None:
                expected_rev = payload.get("expected_revision")
            expected_rev_str = str(expected_rev).strip() if expected_rev is not None else None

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

            new_cfg = RedactRulesConfig(
                schema_version=2,
                default_profile=raw_profile,  # type: ignore[arg-type]
                builtins=builtins_map,
                keywords=kw_list,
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
                redact_op_cache[op_id] = resp_body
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
        except (RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_redact_rules_test_route(request: Request) -> Response:
        """在内存中试跑自定义脱敏规则，不修改磁盘配置（44-C）。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await bindings.read_json_body(request)
            sample = str(payload.get("sample") or payload.get("text") or "")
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
                test_cfg = RedactRulesConfig(
                    schema_version=2,
                    default_profile=base_cfg.default_profile,
                    builtins=builtins_map,
                    keywords=kw_list,
                    legacy_regex_patterns=list(base_cfg.legacy_regex_patterns),
                )
                adhoc = [
                    str(x).strip() for x in (payload.get("adhoc_keywords") or []) if str(x).strip()
                ]
                red_session = RedactionSession(
                    profile=raw_profile,  # type: ignore[arg-type]
                    config=test_cfg,
                    adhoc_keywords=adhoc,
                )
                rep = RedactReport(profile=raw_profile)  # type: ignore[arg-type]
                redacted = redact_text(
                    sample,
                    profile=raw_profile,  # type: ignore[arg-type]
                    report=rep,
                    location="$.sample",
                    session=red_session,
                )
                return {"redacted_text": redacted, "redaction": rep.to_dict()}

            out = await asyncio.to_thread(_run_test)
            return JSONResponse(out, headers={"cache-control": "no-store"})
        except (RedactConfigError, *user_errors) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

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
        Route("/api/audit/export/bundle", audit_export_bundle_route, methods=["POST"]),
        Route("/api/audit/redact-rules", audit_redact_rules_get_route, methods=["GET"]),
        Route("/api/audit/redact-rules", audit_redact_rules_put_route, methods=["PUT"]),
        Route("/api/audit/redact-rules/test", audit_redact_rules_test_route, methods=["POST"]),
    ]
