"""按时间范围与层级筛选的审计导出与打包引擎（设计 0044 §44-B）。

提供两段式导出能力：
1. ``preview_export_selection``：按时区 ``[from, to)`` 事件时间窗与工作区/模型/类型过滤，
   列出命中会话及层级分布，供用户二次勾选会话；
2. ``dry_run_scoped_export``：在不落盘、不输出明文前提下执行完整脱敏预审与体量估算；
3. ``build_scoped_export_bundle``：构建层级 ZIP 审计包（``summary/`` + ``hierarchy/``），
   严格区分 ``stats_only``（白名单聚合统计，零原文）与 ``full_text``（脱敏全文与事件流），
   并强制执行会话数、读取字节、压缩包字节与超时限制。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from xsgent.agent.session import SessionError, SessionStore
from xsgent.app.audit.aggregator import aggregate_multi_audits, build_session_audit
from xsgent.app.audit.charts_text import format_multi_text
from xsgent.app.audit.exporter import render_audit_markdown
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactConfigError,
    RedactionSession,
    RedactProfile,
    RedactReport,
    RedactRulesConfig,
    load_redact_rules_config,
    project_session_stats_only,
    redact_obj,
    redact_text,
)

ContentMode = Literal["stats_only", "full_text"]

MAX_EXPORT_SESSIONS = 200
MAX_READ_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_ZIP_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_DEADLINE_SECONDS = 60.0

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ExportSelectionError(ValueError):
    """导出筛选参数非法（HTTP 400）。"""


class ExportLimitError(ValueError):
    """导出触发资源上限或超时（HTTP 413 / 408）。"""

    def __init__(self, message: str, *, code: str = "LIMIT_EXCEEDED") -> None:
        self.code = code
        super().__init__(message)


@dataclass
class ExportSelection:
    """两段式作用域审计导出选择条件。"""

    time_from: str | None = None
    time_to: str | None = None
    timezone_name: str = "UTC"
    session_ids: list[str] | None = None
    workspaces: list[str] | None = None
    models: list[str] | None = None
    archetypes: list[str] | None = None
    include_archived: bool = True
    include_subagents: bool = False
    content_mode: ContentMode = "stats_only"
    redact_profile: RedactProfile = "strict"
    adhoc_keywords: Sequence[str | KeywordRule] = field(default_factory=list)
    allow_unredacted: bool = False
    max_sessions: int = MAX_EXPORT_SESSIONS
    max_read_bytes: int = MAX_READ_BYTES
    max_zip_bytes: int = MAX_ZIP_BYTES
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS


@dataclass
class SessionCandidate:
    """阶段一筛选命中的单条会话摘要。"""

    session_id: str
    title: str
    workspace: str
    day: str
    model: str
    task_archetype: str
    started_at: str | None
    updated_at: str | None
    event_count_in_window: int
    total_tokens: int
    estimated_bytes: int
    file_fingerprint: str
    is_subagent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "workspace": self.workspace,
            "day": self.day,
            "model": self.model,
            "task_archetype": self.task_archetype,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "event_count_in_window": self.event_count_in_window,
            "total_tokens": self.total_tokens,
            "estimated_bytes": self.estimated_bytes,
            "file_fingerprint": self.file_fingerprint,
            "is_subagent": self.is_subagent,
        }


@dataclass
class ExportPreviewResult:
    """阶段一预览结果。"""

    window_from_iso: str | None
    window_to_iso: str | None
    timezone: str
    total_matched: int
    sessions: list[SessionCandidate]
    by_day: dict[str, int]
    by_workspace: dict[str, int]
    by_model: dict[str, int]
    selection_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": {
                "from": self.window_from_iso,
                "to": self.window_to_iso,
                "timezone": self.timezone,
            },
            "total_matched": self.total_matched,
            "sessions": [s.to_dict() for s in self.sessions],
            "hierarchy_counts": {
                "by_day": dict(self.by_day),
                "by_workspace": dict(self.by_workspace),
                "by_model": dict(self.by_model),
            },
            "selection_fingerprint": self.selection_fingerprint,
        }


@dataclass
class ExportDryRunResult:
    """阶段二干跑预审结果（绝不落盘、绝不含明文敏感值）。"""

    selection_fingerprint: str
    session_count: int
    content_mode: ContentMode
    redact_profile: RedactProfile
    estimated_bytes: int
    redaction: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": True,
            "selection_fingerprint": self.selection_fingerprint,
            "session_count": self.session_count,
            "content_mode": self.content_mode,
            "redact_profile": self.redact_profile,
            "estimated_bytes": self.estimated_bytes,
            "redaction": self.redaction,
            "warnings": list(self.warnings),
        }


@dataclass
class ExportBundleResult:
    """阶段二层级 ZIP 导出结果。"""

    filename: str
    manifest: dict[str, Any]
    redaction: dict[str, Any]
    session_count: int
    output_path: Path | None = None
    zip_bytes: bytes | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": False,
            "filename": self.filename,
            "output": str(self.output_path) if self.output_path is not None else None,
            "session_count": self.session_count,
            "redaction": self.redaction,
            "manifest": self.manifest,
            "warnings": list(self.warnings),
        }


def _resolve_timezone(tz_name: str | None) -> tuple[ZoneInfo, str]:
    name = (tz_name or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError as exc:
        raise ExportSelectionError(f"非法的时区名称：{name}") from exc


def _parse_bound(raw: str | None, tz: ZoneInfo, *, is_end: bool) -> datetime | None:
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    if _DATE_ONLY_RE.match(text):
        dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=tz)
        if is_end:
            # 日期型结束边界按左闭右开包含整天：[from 00:00, to+1d 00:00)
            dt = dt + timedelta(days=1)
        return dt
    # 兼容末尾 Z
    iso_norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_norm)
    except ValueError as exc:
        raise ExportSelectionError(f"非法的时间格式：{text}（需 ISO-8601 或 YYYY-MM-DD）") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def resolve_time_window(
    time_from: str | None,
    time_to: str | None,
    timezone_name: str = "UTC",
) -> tuple[float | None, float | None, str | None, str | None, ZoneInfo, str]:
    """解析时区感知的左闭右开时间窗 ``[start_ts, end_ts)``。"""
    tz, tz_label = _resolve_timezone(timezone_name)
    dt_from = _parse_bound(time_from, tz, is_end=False)
    dt_to = _parse_bound(time_to, tz, is_end=True)
    if dt_from is not None and dt_to is not None and dt_from >= dt_to:
        raise ExportSelectionError("开始时间必须早于结束时间（[from, to) 不能为空区间）")
    start_ts = dt_from.timestamp() if dt_from is not None else None
    end_ts = dt_to.timestamp() if dt_to is not None else None
    return (
        start_ts,
        end_ts,
        dt_from.isoformat(timespec="seconds") if dt_from is not None else None,
        dt_to.isoformat(timespec="seconds") if dt_to is not None else None,
        tz,
        tz_label,
    )


def _event_ts(event: dict[str, Any]) -> float | None:
    for key in ("at", "ts", "timestamp", "created_at", "updated_at"):
        val = event.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.endswith(("Z", "z")):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    return dt.timestamp()
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _in_window(ts: float | None, start_ts: float | None, end_ts: float | None) -> bool:
    if start_ts is None and end_ts is None:
        return True
    if ts is None:
        return False
    if start_ts is not None and ts < start_ts:
        return False
    return not (end_ts is not None and ts >= end_ts)


def _file_fingerprint(path: Path) -> tuple[str, int]:
    try:
        st = path.stat()
        return f"{st.st_size}:{st.st_mtime_ns}", int(st.st_size)
    except OSError:
        return "missing", 0


def _validate_selection_policy(selection: ExportSelection) -> None:
    if selection.content_mode not in ("stats_only", "full_text"):
        raise ExportSelectionError(f"非法的 content_mode：{selection.content_mode}")
    if selection.redact_profile not in ("standard", "strict", "none"):
        raise ExportSelectionError(f"非法的 redact_profile：{selection.redact_profile}")
    if selection.redact_profile == "none" and not selection.allow_unredacted:
        raise ExportSelectionError("未显式授权禁止使用 redact_profile='none'（Fail-closed）")


def _selection_fingerprint(
    candidates: list[SessionCandidate],
    start_iso: str | None,
    end_iso: str | None,
    tz_label: str,
) -> str:
    payload = {
        "from": start_iso,
        "to": end_iso,
        "tz": tz_label,
        "sessions": [(c.session_id, c.file_fingerprint) for c in candidates],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def preview_export_selection(
    store: SessionStore,
    selection: ExportSelection,
) -> ExportPreviewResult:
    """阶段一：按时间窗与多维筛选返回命中会话列表与层级统计。"""
    _validate_selection_policy(selection)
    start_ts, end_ts, start_iso, end_iso, tz, tz_label = resolve_time_window(
        selection.time_from, selection.time_to, selection.timezone_name
    )

    ws_filter = (
        {w.rstrip("/\\") for w in selection.workspaces if w and w.strip()}
        if selection.workspaces
        else None
    )
    model_filter = (
        {m.strip().lower() for m in selection.models if m and m.strip()}
        if selection.models
        else None
    )
    arch_filter = (
        {a.strip().lower() for a in selection.archetypes if a and a.strip() and a.strip() != "all"}
        if selection.archetypes
        else None
    )
    explicit_ids = (
        {s.strip() for s in selection.session_ids if s and s.strip()}
        if selection.session_ids is not None
        else None
    )

    candidates: list[SessionCandidate] = []
    by_day: dict[str, int] = {}
    by_ws: dict[str, int] = {}
    by_model: dict[str, int] = {}
    scanned_bytes = 0
    started = time.monotonic()

    for summary in store.list_sessions(
        include_archived=selection.include_archived,
        include_temp=True,
    ):
        sid = summary.id
        if explicit_ids is not None and sid not in explicit_ids:
            continue
        is_sub = bool(getattr(summary, "parent_id", None))
        if is_sub and not selection.include_subagents and explicit_ids is None:
            continue

        ws_norm = str(summary.cwd or "").rstrip("/\\")
        if ws_filter is not None and ws_norm not in ws_filter:
            continue

        model_name = str(getattr(summary, "model", None) or "")
        before, size = _file_fingerprint(store.path_for(sid))
        scanned_bytes += size
        if scanned_bytes > selection.max_read_bytes:
            raise ExportLimitError("预审读取字节超过上限", code="MAX_READ_BYTES_EXCEEDED")
        if time.monotonic() - started > selection.deadline_seconds:
            raise ExportLimitError("预审耗时超过上限", code="DEADLINE_EXCEEDED")
        try:
            events = store.read_events(sid)
        except (SessionError, OSError):
            continue

        in_win_events: list[dict[str, Any]] = []
        first_ts: float | None = None
        last_ts: float | None = None
        total_tokens = 0
        archetype = "unknown"

        has_activity_events = any(
            isinstance(ev, dict) and ev.get("type") not in ("meta", "session", "header")
            for ev in events
        )
        any_activity_ts = False
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "")
            ev_t = _event_ts(ev)
            if not model_name and ev.get("model"):
                model_name = str(ev.get("model") or "")
            if ev_type == "session_meta" and ev.get("task_archetype"):
                archetype = str(ev.get("task_archetype") or archetype)
            if has_activity_events and ev_type in ("meta", "session", "header"):
                continue
            if ev_t is not None:
                any_activity_ts = True
            if not _in_window(ev_t, start_ts, end_ts):
                continue
            in_win_events.append(ev)
            if ev_t is not None:
                if first_ts is None or ev_t < first_ts:
                    first_ts = ev_t
                if last_ts is None or ev_t > last_ts:
                    last_ts = ev_t
            usage = ev.get("usage")
            if isinstance(usage, dict):
                total_tokens += int(
                    usage.get("total_tokens")
                    or (
                        int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                        + int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                    )
                )

        # 若有时间窗限制且会话在窗口内没有任何事件，则跳过
        if (start_ts is not None or end_ts is not None) and not in_win_events:
            if any_activity_ts:
                continue
            # 兜底检查 summary.updated_at / created_at（仅针对极简无 ts 事件的旧会话）
            fallback_ts = getattr(summary, "updated_at", None) or getattr(
                summary, "created_at", None
            )
            fallback_f = float(fallback_ts) if isinstance(fallback_ts, (int, float)) else None
            if not _in_window(fallback_f, start_ts, end_ts):
                continue
            first_ts = fallback_f
            last_ts = fallback_f

        if model_filter is not None and model_name.lower() not in model_filter:
            continue
        if arch_filter is not None and archetype.lower() not in arch_filter:
            continue

        anchor_ts = first_ts or last_ts
        if anchor_ts is not None:
            day_str = datetime.fromtimestamp(anchor_ts, tz=tz).strftime("%Y-%m-%d")
            started_iso = datetime.fromtimestamp(first_ts or anchor_ts, tz=tz).isoformat(
                timespec="seconds"
            )
            updated_iso = datetime.fromtimestamp(last_ts or anchor_ts, tz=tz).isoformat(
                timespec="seconds"
            )
        else:
            day_str = "unknown"
            started_iso = None
            updated_iso = None

        fp_str, fsize = _file_fingerprint(store.path_for(sid))
        if fp_str != before:
            raise ExportSelectionError("会话在预审期间变化，请重试")
        cand = SessionCandidate(
            session_id=sid,
            title=str(summary.title or sid),
            workspace=ws_norm,
            day=day_str,
            model=model_name or "unknown",
            task_archetype=archetype,
            started_at=started_iso,
            updated_at=updated_iso,
            event_count_in_window=len(in_win_events),
            total_tokens=total_tokens,
            estimated_bytes=fsize,
            file_fingerprint=fp_str,
            is_subagent=is_sub,
        )
        candidates.append(cand)
        if len(candidates) > selection.max_sessions:
            raise ExportLimitError("选中会话数超过上限", code="MAX_SESSIONS_EXCEEDED")
        by_day[day_str] = by_day.get(day_str, 0) + 1
        by_ws[ws_norm or "(unknown)"] = by_ws.get(ws_norm or "(unknown)", 0) + 1
        by_model[cand.model] = by_model.get(cand.model, 0) + 1

    # 按时间倒序稳定排序
    candidates.sort(key=lambda c: (c.updated_at or "", c.session_id), reverse=True)
    sel_fp = _selection_fingerprint(candidates, start_iso, end_iso, tz_label)
    return ExportPreviewResult(
        window_from_iso=start_iso,
        window_to_iso=end_iso,
        timezone=tz_label,
        total_matched=len(candidates),
        sessions=candidates,
        by_day=dict(sorted(by_day.items(), reverse=True)),
        by_workspace=dict(sorted(by_ws.items(), key=lambda kv: (-kv[1], kv[0]))),
        by_model=dict(sorted(by_model.items(), key=lambda kv: (-kv[1], kv[0]))),
        selection_fingerprint=sel_fp,
    )


def _safe_slug(raw: str, fallback: str) -> str:
    slug = _SAFE_SEGMENT_RE.sub("-", (raw or "").strip()).strip("-")
    return slug[:64] if slug else fallback


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _render_transcript_markdown(
    audit_doc: dict[str, Any],
    *,
    session_label: str,
) -> str:
    lines = [f"# 会话正文记录：{session_label}", ""]
    messages = audit_doc.get("messages")
    if not isinstance(messages, list) or not messages:
        lines.append("（该时间窗内无对话正文）")
        return "\n".join(lines) + "\n"
    for idx, item in enumerate(messages, 1):
        msg = item.get("message") if isinstance(item, dict) else None
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "unknown")
        content = msg.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        lines.extend([f"## {idx}. {role}", "", text or "（空）", ""])
    return "\n".join(lines) + "\n"


def _build_scoped_artifacts(
    store: SessionStore,
    selection: ExportSelection,
    *,
    rules_config: RedactRulesConfig | None = None,
) -> tuple[
    ExportPreviewResult,
    dict[str, bytes],
    dict[str, Any],
    RedactReport,
    list[str],
]:
    """核心单次快照构建管线：供 dry-run 与 bundle 共同复用，保证口径完全一致。"""
    t0 = time.monotonic()
    _validate_selection_policy(selection)

    # Fail-closed 加载脱敏规则（即使命中 0 会话也先校验配置合法性）
    cfg = rules_config if rules_config is not None else load_redact_rules_config(strict_fail=True)

    preview = preview_export_selection(store, selection)
    if preview.total_matched > selection.max_sessions:
        raise ExportLimitError(
            f"选中会话数（{preview.total_matched}）超过单次导出上限（{selection.max_sessions}），请缩小时间范围或减少勾选",
            code="MAX_SESSIONS_EXCEEDED",
        )

    start_ts, end_ts, start_iso, end_iso, _, tz_label = resolve_time_window(
        selection.time_from, selection.time_to, selection.timezone_name
    )
    window_tuple: tuple[float, float] | None = None
    if start_ts is not None or end_ts is not None:
        w_start = start_ts if start_ts is not None else 0.0
        w_end = end_ts if end_ts is not None else datetime.now().timestamp() + 86400.0
        window_tuple = (w_start, w_end)

    red_session = RedactionSession(
        profile=selection.redact_profile,
        config=cfg,
        adhoc_keywords=selection.adhoc_keywords,
        workspaces=[c.workspace for c in preview.sessions if c.workspace],
    )
    report = RedactReport(profile=selection.redact_profile)
    if selection.redact_profile == "none":
        report.unredacted = True

    warnings: list[str] = []
    raw_audits: list[dict[str, Any]] = []
    stats_rows: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    session_index: list[dict[str, Any]] = []
    total_read_bytes = 0

    for cand in preview.sessions:
        if time.monotonic() - t0 > selection.deadline_seconds:
            raise ExportLimitError(
                f"导出耗时超过上限（{selection.deadline_seconds:.0f}s），请缩小导出范围",
                code="DEADLINE_EXCEEDED",
            )

        fpath = store.path_for(cand.session_id)
        fp_before, fsize = _file_fingerprint(fpath)
        if fp_before == "missing" or fp_before != cand.file_fingerprint:
            raise ExportSelectionError("会话在导出期间变化，请重新预审")
        total_read_bytes += fsize
        if total_read_bytes > selection.max_read_bytes:
            raise ExportLimitError(
                f"累计读取字节超过上限（{selection.max_read_bytes // (1024 * 1024)} MiB），"
                "请缩小范围或改用 stats_only",
                code="MAX_READ_BYTES_EXCEEDED",
            )

        try:
            audit_doc = build_session_audit(
                store,
                cand.session_id,
                include_messages=(selection.content_mode == "full_text"),
                window=window_tuple,
                include_children=False,
            )
        except (SessionError, OSError) as exc:
            raise ExportSelectionError("选中会话不可读，请重新预审") from exc

        fp_after, _ = _file_fingerprint(fpath)
        if fp_after != fp_before:
            raise ExportSelectionError("会话在导出期间变化，请重新预审")

        raw_audits.append(audit_doc)

        # 层级目录路径（strict 使用一致化别名，standard 使用安全 slug）
        day_dir = _safe_slug(cand.day, "unknown-day")
        if selection.redact_profile != "none":
            ws_dir = red_session.alias("WS", cand.workspace or "unknown")
            sess_dir = red_session.alias("SESSION", cand.session_id)
        else:
            ws_leaf = Path(cand.workspace).name if cand.workspace else "workspace"
            ws_dir = _safe_slug(ws_leaf, "workspace")
            sess_dir = _safe_slug(cand.session_id, "session")

        base_dir = f"hierarchy/{day_dir}/{ws_dir}/{sess_dir}"
        sess_files: list[str] = []

        if selection.content_mode == "stats_only":
            projected = project_session_stats_only(
                audit_doc,
                session=red_session,
                profile=selection.redact_profile,
            )
            cleaned_metrics = projected
            stats_rows.append(cleaned_metrics)
            metrics_bytes = (
                json.dumps(cleaned_metrics, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            files[f"{base_dir}/metrics.json"] = metrics_bytes
            sess_files.append(f"{base_dir}/metrics.json")

            # stats_only 下的精简 Markdown 摘要（不包含任何对话正文）
            md_lines = [
                f"# 会话统计摘要：{cleaned_metrics['session']['id']}",
                "",
                f"- 工作区：`{cleaned_metrics['session']['workspace_alias']}`",
                f"- 模型：`{cleaned_metrics['session'].get('model') or 'unknown'}`",
                f"- 任务类型：`{cleaned_metrics['session'].get('task_archetype') or 'unknown'}`",
                f"- LLM 请求数：`{cleaned_metrics['usage'].get('llm_calls', 0)}`",
                f"- 总 Tokens：`{cleaned_metrics['usage'].get('total_tokens', 0)}`",
                f"- 健康评分：`{cleaned_metrics['diagnostics'].get('health_score')}`",
                "",
            ]
            files[f"{base_dir}/report.md"] = ("\n".join(md_lines)).encode("utf-8")
            sess_files.append(f"{base_dir}/report.md")
        else:
            cleaned_doc = redact_obj(
                audit_doc,
                profile=selection.redact_profile,
                workspace=cand.workspace,
                report=report,
                path=f"$.sessions[{len(session_index)}]",
                session=red_session,
            )
            if selection.redact_profile == "strict" and isinstance(
                cleaned_doc.get("session"), dict
            ):
                cleaned_doc["session"]["id"] = sess_dir
            cleaned_doc["redaction"] = report.to_dict()

            metrics_bytes = (json.dumps(cleaned_doc, ensure_ascii=False, indent=2) + "\n").encode(
                "utf-8"
            )
            files[f"{base_dir}/metrics.json"] = metrics_bytes
            sess_files.append(f"{base_dir}/metrics.json")

            report_md = redact_text(
                render_audit_markdown(cleaned_doc),
                profile=selection.redact_profile,
                workspace=cand.workspace,
                report=report,
                location=f"$.sessions[{len(session_index)}].report_md",
                session=red_session,
            )
            files[f"{base_dir}/report.md"] = report_md.encode("utf-8")
            sess_files.append(f"{base_dir}/report.md")

            transcript_md = _render_transcript_markdown(cleaned_doc, session_label=sess_dir)
            files[f"{base_dir}/transcript.md"] = transcript_md.encode("utf-8")
            sess_files.append(f"{base_dir}/transcript.md")

            # 窗口过滤后的脱敏事件流
            try:
                raw_events = store.read_events(cand.session_id)
            except (SessionError, OSError) as exc:
                raise ExportSelectionError("选中会话不可读，请重新预审") from exc
            if _file_fingerprint(fpath)[0] != fp_before:
                raise ExportSelectionError("会话在导出期间变化，请重新预审")
            redacted_lines: list[str] = []
            for ev in raw_events:
                if not isinstance(ev, dict):
                    continue
                if not _in_window(_event_ts(ev), start_ts, end_ts):
                    continue
                red_ev = redact_obj(
                    ev,
                    profile=selection.redact_profile,
                    workspace=cand.workspace,
                    report=report,
                    path=f"$.sessions[{len(session_index)}].events",
                    session=red_session,
                )
                redacted_lines.append(json.dumps(red_ev, ensure_ascii=False))
            files[f"{base_dir}/events.jsonl"] = ("\n".join(redacted_lines) + "\n").encode("utf-8")
            sess_files.append(f"{base_dir}/events.jsonl")

        session_index.append(
            {
                "session_alias": sess_dir,
                "workspace_alias": ws_dir,
                "day": day_dir,
                "model": red_session.alias("MODEL", cand.model)
                if selection.redact_profile != "none"
                else cand.model,
                "task_archetype": cand.task_archetype
                if cand.task_archetype in ("general", "qa_research", "media_analysis", "unknown")
                else "unknown",
                "files": sess_files,
            }
        )

    if selection.content_mode == "stats_only":
        # 汇总只能读取已经白名单投影的指标，不能再回到原始审计树。
        # 尚未完成专门的 RSI / choices / traces 统计投影，明确省略而非带入正文。
        totals = {
            key: sum(row["usage"][key] for row in stats_rows)
            if stats_rows and all(row["usage"].get(key) is not None for row in stats_rows)
            else None
            for key in (
                "llm_calls",
                "input_tokens",
                "output_tokens",
                "cached_tokens",
                "reasoning_tokens",
                "total_tokens",
            )
        }
        summary = {
            "content_mode": "stats_only",
            "session_count": len(stats_rows),
            "usage": totals,
            "sessions": stats_rows,
            "coverage": {"rsi": "omitted", "choices": "omitted", "traces": "omitted"},
        }
        files["summary/audit-multi.json"] = (
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        files["summary/audit-multi.md"] = (
            "# 作用域统计摘要\n\n"
            + f"- 会话数：{len(stats_rows)}\n- 总 Tokens：{totals['total_tokens']}\n"
        ).encode("utf-8")
    else:
        # 作用域内跨会话聚合（严格只基于选中的 raw_audits，不扫描全盘）
        multi_raw = aggregate_multi_audits(raw_audits)

        multi_clean = redact_obj(
            multi_raw,
            profile=selection.redact_profile,
            report=report,
            path="$.summary",
            session=red_session,
        )
        multi_clean["redaction"] = report.to_dict()
        files["summary/audit-multi.json"] = (
            json.dumps(multi_clean, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")

        multi_md = redact_text(
            format_multi_text(multi_clean, by_model=True) + "\n",
            profile=selection.redact_profile,
            report=report,
            location="$.summary.md",
            session=red_session,
        )
        files["summary/audit-multi.md"] = multi_md.encode("utf-8")

        rsi_doc = multi_clean.get("rsi") if isinstance(multi_clean.get("rsi"), dict) else {}
        files["summary/rsi.json"] = (
            json.dumps(rsi_doc, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")

        # 仅保留选中会话与时间窗内的 choices / traces
        selected_sid_set = {c.session_id for c in preview.sessions}
        try:
            from xsgent.agent.choices import load_choice_history
            from xsgent.agent.trace_audit import (
                build_lifecycle_traces_audit,
                load_global_trace,
            )

            scoped_choices = [
                ev
                for ev in load_choice_history(days=None)
                if isinstance(ev, dict)
                and str(ev.get("session_id") or "") in selected_sid_set
                and _in_window(_event_ts(ev), start_ts, end_ts)
            ]
            choices_doc = redact_obj(
                {"count": len(scoped_choices), "events": scoped_choices},
                profile=selection.redact_profile,
                report=report,
                path="$.choices",
                session=red_session,
            )
            files["summary/choices.json"] = (
                json.dumps(choices_doc, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")

            scoped_global = [
                ev
                for ev in load_global_trace(since_days=None)
                if isinstance(ev, dict)
                and str(ev.get("session_id") or "") in selected_sid_set
                and _in_window(_event_ts(ev), start_ts, end_ts)
            ]
            traces_doc = redact_obj(
                build_lifecycle_traces_audit(
                    session_events=[],
                    choice_events=scoped_choices,
                    global_events=scoped_global,
                    since_days=None,
                ),
                profile=selection.redact_profile,
                report=report,
                path="$.traces",
                session=red_session,
            )
            files["summary/traces.json"] = (
                json.dumps(traces_doc, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
        except Exception:
            # 可选辅助指标模块异常时不阻断主导出
            pass

    if time.monotonic() - t0 > selection.deadline_seconds:
        raise ExportLimitError("导出耗时超过上限", code="DEADLINE_EXCEEDED")
    if any(
        _file_fingerprint(store.path_for(c.session_id))[0] != c.file_fingerprint
        for c in preview.sessions
    ):
        raise ExportSelectionError("会话在导出期间变化，请重新预审")
    manifest = {
        "schema_version": "2.0",
        "kind": "scoped_hierarchical_bundle",
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "content_mode": selection.content_mode,
        "scope": {
            "from": start_iso,
            "to": end_iso,
            "timezone": tz_label,
            "session_count": len(session_index),
            "selection_fingerprint": preview.selection_fingerprint,
        },
        "redaction": report.to_dict(),
        "sessions": session_index,
        "warnings": warnings,
        "sha256": {name: _sha256_bytes(data) for name, data in sorted(files.items())},
    }
    return preview, files, manifest, report, warnings


def dry_run_scoped_export(
    store: SessionStore,
    selection: ExportSelection,
    *,
    rules_config: RedactRulesConfig | None = None,
) -> ExportDryRunResult:
    """阶段二干跑预审：完整运行脱敏管线并返回命中统计与体量估算，不落盘、不输出明文。"""
    preview, files, _manifest, report, warnings = _build_scoped_artifacts(
        store, selection, rules_config=rules_config
    )
    est_bytes = sum(len(data) for data in files.values())
    return ExportDryRunResult(
        selection_fingerprint=preview.selection_fingerprint,
        session_count=len(preview.sessions),
        content_mode=selection.content_mode,
        redact_profile=selection.redact_profile,
        estimated_bytes=est_bytes,
        redaction=report.to_dict(),
        warnings=warnings,
    )


def build_scoped_export_bundle(
    store: SessionStore,
    selection: ExportSelection,
    *,
    out_path: Path | None = None,
    rules_config: RedactRulesConfig | None = None,
    return_bytes: bool = False,
) -> ExportBundleResult:
    """阶段二正式导出：生成层级 ZIP 审计包（带 ``manifest.json`` 与 SHA-256 清单）。"""
    preview, files, manifest, report, warnings = _build_scoped_artifacts(
        store, selection, rules_config=rules_config
    )
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            zf.writestr(name, files[name])
        zf.writestr("manifest.json", manifest_bytes)

    zip_data = buf.getvalue()
    if len(zip_data) > selection.max_zip_bytes:
        raise ExportLimitError(
            f"导出压缩包大小（{len(zip_data) // (1024 * 1024)} MiB）超过上限"
            f"（{selection.max_zip_bytes // (1024 * 1024)} MiB），请改用 stats_only 或分批导出",
            code="MAX_ZIP_BYTES_EXCEEDED",
        )

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    mode_tag = "stats" if selection.content_mode == "stats_only" else "full"
    filename = f"xsgent-audit-{mode_tag}-{stamp}.zip"

    written_path: Path | None = None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(zip_data)
        written_path = out_path
        filename = out_path.name

    return ExportBundleResult(
        filename=filename,
        manifest=manifest,
        redaction=report.to_dict(),
        session_count=len(preview.sessions),
        output_path=written_path,
        zip_bytes=zip_data if return_bytes else None,
        warnings=warnings,
    )


__all__ = [
    "DEFAULT_DEADLINE_SECONDS",
    "MAX_EXPORT_SESSIONS",
    "MAX_READ_BYTES",
    "MAX_ZIP_BYTES",
    "ContentMode",
    "ExportBundleResult",
    "ExportDryRunResult",
    "ExportLimitError",
    "ExportPreviewResult",
    "ExportSelection",
    "ExportSelectionError",
    "RedactConfigError",
    "SessionCandidate",
    "build_scoped_export_bundle",
    "dry_run_scoped_export",
    "preview_export_selection",
    "resolve_time_window",
]
