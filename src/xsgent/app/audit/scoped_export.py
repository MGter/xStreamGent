"""按时间范围与层级筛选的审计导出与打包引擎（设计 0044 §44-B）。

提供两段式导出能力：
1. ``preview_export_selection``：按时区 ``[from, to)`` 事件时间窗与工作区/模型/类型过滤，
   列出命中会话及层级分布，供用户二次勾选会话；
2. ``dry_run_scoped_export``：在不落盘、不输出明文前提下执行完整脱敏预审与体量估算；
3. ``build_scoped_export_bundle``：构建层级 ZIP 审计包（``summary/`` + ``hierarchy/``），
   严格区分 ``stats_only``（白名单聚合统计，零原文）与 ``full_text``（脱敏全文与事件流），
   默认不限会话数、累计字节和处理时间；按会话构建脱敏临时成员，再流式压缩 ZIP，
   保留显式预算与记录结构校验。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from xsgent.agent.session import SessionError, SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.economics import effective_model_prices
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactConfigError,
    RedactionSession,
    RedactProfile,
    RedactReport,
    RedactRulesConfig,
    load_redact_rules_config,
    project_choices_stats_only,
    project_rsi_stats_only,
    project_session_stats_only,
    project_traces_stats_only,
    redact_text,
)
from xsgent.app.audit.temp_lease import cleanup_orphan_audit_temp_dirs
from xsgent.config import ModelPrice

ContentMode = Literal["stats_only", "full_text"]
ExportProgress = Callable[[str, int, int], None]
ExportCancelled = Callable[[], bool]
DEFAULT_EXPORT_SECTIONS: tuple[str, ...] = ("model", "harness", "user", "rsi")
VALID_EXPORT_SECTIONS: tuple[str, ...] = (*DEFAULT_EXPORT_SECTIONS, "execution_trace")

MAX_EXPORT_SESSIONS = 200
MAX_READ_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_SESSION_READ_BYTES = 32 * 1024 * 1024  # 32 MiB 单会话逻辑上限
MAX_SESSION_LINE_BYTES = 8 * 1024 * 1024  # 8 MiB 单行事件上限
MAX_ZIP_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_DEADLINE_SECONDS = 60.0

_PREVIEW_MTIME_SKEW_SECONDS = 86_400.0
_SINGLE_SESSION_SKIP_CODES = frozenset(
    {
        "SESSION_TOO_LARGE",
        "SESSION_LINE_TOO_LARGE",
        "SESSION_EVENTS_EXCEEDED",
        "SESSION_DEPTH_EXCEEDED",
    }
)

# Only these event families feed the lifecycle aggregate. Messages, model
# responses and unfiltered tool results never enter the cross-session buffer.
_LIFECYCLE_TYPES = frozenset(
    {
        "compaction/completed",
        "context/filtered",
        "read/budget_capped",
        "tool/executed",
        "harness/effort_policy",
        "effort/adjusted",
        "mcp/discovery",
        "session/recovered",
        "recovery/attempted",
        "schedule/triggered",
        "schedule/completed",
        "schedule/skipped",
        "schedule/failed",
        "remote/connect",
        "sandbox/init",
    }
)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ExportCancelledError(Exception):
    """Cooperative cancellation: never publish an incomplete export."""


def _check_cancelled(cancelled: ExportCancelled | None) -> None:
    if cancelled is not None and cancelled():
        raise ExportCancelledError()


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
    include_cost: bool = False
    include_sections: tuple[str, ...] | None = None
    content_mode: ContentMode = "stats_only"
    redact_profile: RedactProfile = "strict"
    text_session_ids: list[str] | None = None
    adhoc_keywords: Sequence[str | KeywordRule] = field(default_factory=list)
    allow_unredacted: bool = False
    max_sessions: int | None = None
    max_read_bytes: int | None = None
    max_zip_bytes: int | None = None
    deadline_seconds: float | None = None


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
    skipped_count: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": {
                "from": self.window_from_iso,
                "to": self.window_to_iso,
                "timezone": self.timezone,
            },
            "total_matched": self.total_matched,
            "skipped_count": self.skipped_count,
            "truncated": self.truncated,
            "sessions": [s.to_dict() for s in self.sessions],
            "hierarchy_counts": {
                "by_day": dict(self.by_day),
                "by_workspace": dict(self.by_workspace),
                "by_model": dict(self.by_model),
            },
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


def _resolve_timezone(tz_name: str | None) -> tuple[tzinfo, str]:
    name = (tz_name or "UTC").strip() or "UTC"
    if name == "UTC":
        return UTC, name
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError as exc:
        raise ExportSelectionError("非法的时区名称") from exc


def _parse_bound(raw: str | None, tz: tzinfo, *, is_end: bool) -> datetime | None:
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
        raise ExportSelectionError("非法的时间格式（需 ISO-8601 或 YYYY-MM-DD）") from exc
    if dt.tzinfo is None:
        raise ExportSelectionError("ISO 时间必须包含明确的时区偏移")
    return dt.astimezone(tz)


def resolve_time_window(
    time_from: str | None,
    time_to: str | None,
    timezone_name: str = "UTC",
) -> tuple[float | None, float | None, str | None, str | None, tzinfo, str]:
    """解析时区感知的左闭右开时间窗 ``[start_ts, end_ts)``。"""
    tz, tz_label = _resolve_timezone(timezone_name)
    dt_from = _parse_bound(time_from, tz, is_end=False)
    dt_to = _parse_bound(time_to, tz, is_end=True)
    if dt_from is not None and dt_to is not None and dt_from.timestamp() >= dt_to.timestamp():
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
        if (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and val > 0
            and math.isfinite(val)
        ):
            return float(val)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.endswith(("Z", "z")):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    return None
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


def _read_snapshot(
    store: SessionStore,
    sid: str,
    *,
    remaining: int | None,
    deadline: float,
    cancelled: ExportCancelled | None = None,
) -> tuple[list[dict[str, Any]], str, int]:
    """Bound logical reads, reject malformed lines, and hash complete logical events.

    The exported payload consumes this exact in-memory snapshot, not a second
    tolerant read through the session aggregator.
    """
    from xsgent.agent.storage.types import StorageError

    _check_cancelled(cancelled)
    before = store.fingerprint(sid)
    if before is None:
        raise ExportSelectionError("选中会话不存在")
    try:
        size = store.logical_size(sid)
        if remaining is not None and size > MAX_SESSION_READ_BYTES:
            raise ExportLimitError("单会话逻辑大小超限", code="SESSION_TOO_LARGE")
        if remaining is not None and size > remaining:
            raise ExportLimitError("逻辑读取超限", code="MAX_READ_BYTES_EXCEEDED")
        if store.verify_session(sid):
            raise ExportSelectionError("会话封存完整性校验失败")
        events: list[dict[str, Any]] = []
        seen: set[str] = set()
        digest = hashlib.sha256()
        consumed = 0
        for line in store.iter_lines(sid):
            _check_cancelled(cancelled)
            if time.monotonic() > deadline:
                raise ExportLimitError("读取超时", code="DEADLINE_EXCEEDED")
            consumed += len(line) + 1
            if remaining is not None and len(line) > MAX_SESSION_LINE_BYTES:
                raise ExportLimitError("单条会话事件超过大小上限", code="SESSION_LINE_TOO_LARGE")
            if remaining is not None and consumed > remaining:
                raise ExportLimitError("会话事件或累计读取超限", code="MAX_READ_BYTES_EXCEEDED")
            digest.update(len(line).to_bytes(8, "big"))
            digest.update(line)
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except (UnicodeError, ValueError, RecursionError) as exc:
                raise ExportSelectionError("会话包含不可解析事件") from exc
            if not isinstance(ev, dict) or not isinstance(ev.get("type"), str):
                raise ExportSelectionError("会话包含不可解析事件")
            pending: list[tuple[Any, int]] = [(ev, 0)]
            while pending:
                value, depth = pending.pop()
                if depth > 64:
                    raise ExportLimitError("事件嵌套超限", code="SESSION_DEPTH_EXCEEDED")
                if isinstance(value, dict):
                    pending.extend((v, depth + 1) for v in value.values())
                elif isinstance(value, list):
                    pending.extend((v, depth + 1) for v in value)
            eid = ev.get("event_id")
            if isinstance(eid, str) and eid:
                if eid in seen:
                    raise ExportSelectionError("会话存在重复事件 ID")
                seen.add(eid)
            events.append(ev)
            if remaining is not None and len(events) > 100_000:
                raise ExportLimitError("单会话事件数量超限", code="SESSION_EVENTS_EXCEEDED")
        active = store.path_for(sid)
        if active.is_file():
            with active.open("rb") as handle:
                if handle.seek(0, os.SEEK_END) > 0:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        raise ExportSelectionError("会话有未完成尾行，请稍后重试")
        if not events or events[0].get("type") != "meta":
            raise ExportSelectionError("会话缺少必要身份事件")
        if store.fingerprint(sid) != before or store.logical_size(sid) != size:
            raise ExportSelectionError("会话在读取期间变化，请重新预审")
        # iter_lines excludes CR before LF and incomplete trailing bytes. We
        # explicitly treat this as an analysis-only complete-line snapshot.
        return events, digest.hexdigest(), max(size, consumed)
    except (OSError, StorageError, SessionError) as exc:
        raise ExportSelectionError("会话不可安全读取") from exc


def _normalized_sections(selection: ExportSelection) -> tuple[str, ...]:
    if selection.include_sections is None:
        return DEFAULT_EXPORT_SECTIONS
    seen: list[str] = []
    for item in selection.include_sections:
        if item not in VALID_EXPORT_SECTIONS:
            raise ExportSelectionError(f"不支持的导出模块：{item}")
        if item not in seen:
            seen.append(item)
    if not seen:
        raise ExportSelectionError("请至少选择一个审计导出模块")
    return tuple(seen)


def _validate_selection_policy(selection: ExportSelection) -> None:
    # Explicit programmatic budgets remain available. UI exports do not
    # impose a global quota; transport and malformed-record guards are separate.
    for value in (selection.max_sessions, selection.max_read_bytes, selection.max_zip_bytes):
        if value is not None and (type(value) is not int or value <= 0):
            raise ExportLimitError("导出资源限制不合法")
    if selection.deadline_seconds is not None and (
        type(selection.deadline_seconds) not in (int, float)
        or not math.isfinite(selection.deadline_seconds)
        or selection.deadline_seconds <= 0
    ):
        raise ExportLimitError("导出资源限制不合法")
    if type(selection.include_cost) is not bool:
        raise ExportSelectionError("非法费用导出标志")
    _normalized_sections(selection)
    if selection.content_mode not in ("stats_only", "full_text"):
        raise ExportSelectionError(f"非法的 content_mode：{selection.content_mode}")
    if selection.redact_profile not in ("standard", "strict", "none"):
        raise ExportSelectionError(f"非法的 redact_profile：{selection.redact_profile}")
    if selection.redact_profile == "none":
        raise ExportSelectionError("安全 ZIP 不允许关闭脱敏")
    if selection.session_ids is not None and len(set(selection.session_ids)) != len(
        selection.session_ids
    ):
        raise ExportSelectionError("会话选择不能重复")
    if selection.content_mode == "full_text" and not selection.session_ids:
        raise ExportSelectionError("全文需要明确选择会话")
    if selection.text_session_ids is not None:
        text_ids = set(selection.text_session_ids)
        if (
            len(text_ids) != len(selection.text_session_ids)
            or not text_ids <= set(selection.session_ids or ())
            or selection.content_mode != "full_text"
        ):
            raise ExportSelectionError("全文集合必须是已选会话的子集")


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


def _peek_session_meta(store: SessionStore, sid: str) -> dict[str, Any] | None:
    """仅读取首行 meta 事件用于候选发现前置剪枝，避免为不匹配会话扫描整份日志。"""
    from xsgent.agent.storage.types import StorageError

    try:
        first = next(store.iter_lines(sid), None)
        if first is None or len(first) > 64 * 1024:
            return None
        ev = json.loads(first)
        if isinstance(ev, dict) and ev.get("type") == "meta":
            return ev
        return None
    except (OSError, StorageError, SessionError, UnicodeError, ValueError, RecursionError):
        return None


def preview_export_selection(
    store: SessionStore,
    selection: ExportSelection,
    *,
    truncate_discovery: bool = False,
    progress: ExportProgress | None = None,
    cancelled: ExportCancelled | None = None,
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
    skipped_count = 0
    truncated = False
    started = time.monotonic()
    deadline = (
        started + selection.deadline_seconds if selection.deadline_seconds is not None else math.inf
    )

    ordered_ids = store.list_ids()
    known_ids = set(ordered_ids)
    if explicit_ids is not None and not explicit_ids <= known_ids:
        raise ExportSelectionError("选中会话不存在")
    target_ids = ordered_ids if explicit_ids is None else sorted(explicit_ids)
    for index, sid in enumerate(target_ids):
        _check_cancelled(cancelled)
        if progress is not None:
            progress("scanning", index, len(target_ids))
        if explicit_ids is None:
            if time.monotonic() > deadline:
                if truncate_discovery:
                    truncated = True
                    break
                raise ExportLimitError("预审耗时超限", code="DEADLINE_EXCEEDED")
            if start_ts is not None:
                fp_disk = store.fingerprint(sid)
                if fp_disk is None:
                    continue
                effective_mtime = max(
                    fp_disk.mtime,
                    fp_disk.manifest_mtime_ns / 1_000_000_000 if fp_disk.manifest_mtime_ns else 0.0,
                )
                if effective_mtime > 0 and effective_mtime < start_ts - _PREVIEW_MTIME_SKEW_SECONDS:
                    continue
            peeked = _peek_session_meta(store, sid)
            if peeked is not None:
                if bool(peeked.get("parent_id")) and not selection.include_subagents:
                    continue
                if ws_filter is not None:
                    peek_ws = str(peeked.get("cwd") or "").rstrip("/\\")
                    if peek_ws not in ws_filter:
                        continue
            if (
                truncate_discovery
                and selection.max_read_bytes is not None
                and selection.max_read_bytes - scanned_bytes <= 0
            ):
                truncated = True
                break
        try:
            events, fp_str, fsize = _read_snapshot(
                store,
                sid,
                remaining=(
                    selection.max_read_bytes - scanned_bytes
                    if selection.max_read_bytes is not None
                    else None
                ),
                deadline=deadline,
                cancelled=cancelled,
            )
        except ExportSelectionError:
            if explicit_ids is not None:
                raise
            skipped_count += 1
            continue
        except ExportLimitError as exc:
            if explicit_ids is not None:
                raise
            if exc.code in _SINGLE_SESSION_SKIP_CODES:
                skipped_count += 1
                continue
            if truncate_discovery and exc.code in ("MAX_READ_BYTES_EXCEEDED", "DEADLINE_EXCEEDED"):
                truncated = True
                break
            raise
        scanned_bytes += fsize
        meta = events[0]
        is_sub = bool(meta.get("parent_id"))
        if is_sub and not selection.include_subagents and explicit_ids is None:
            continue
        archived = False
        title = sid
        model_name = str(meta.get("model") or "")
        for ev in events:
            if ev.get("type") == "session/archive":
                archived = bool(ev.get("archived", True))
            elif ev.get("type") == "session/title":
                title = str(ev.get("title") or sid)
            elif ev.get("type") == "session/model":
                model_name = str(ev.get("model") or model_name)
        if archived and not selection.include_archived:
            continue
        ws_norm = str(meta.get("cwd") or "").rstrip("/\\")
        if ws_filter is not None and ws_norm not in ws_filter:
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

        if not in_win_events or not has_activity_events:
            continue

        if model_filter is not None and model_name.lower() not in model_filter:
            continue
        if arch_filter is not None:
            # Use the same deterministic classifier as audit stats. Older logs
            # do not persist a task_archetype event; silently treating them as
            # unknown would drop valid filtered sessions. Reuse the bounded
            # snapshot already read, not a second unbounded session scan.
            selected = [meta, *(ev for ev in in_win_events if ev.get("type") != "meta")]
            classification = build_session_audit(
                store,
                sid,
                include_children=False,
                prices={},
                source_events=selected,
            )
            archetype = str(classification["session"]["task_archetype"])
            if time.monotonic() > deadline:
                raise ExportLimitError("预审耗时超限", code="DEADLINE_EXCEEDED")
            if archetype.lower() not in arch_filter:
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

        cand = SessionCandidate(
            session_id=sid,
            title=title,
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
        if selection.max_sessions is not None and len(candidates) >= selection.max_sessions:
            if truncate_discovery and explicit_ids is None:
                truncated = True
                break
            raise ExportLimitError("选中会话数超过上限", code="MAX_SESSIONS_EXCEEDED")
        candidates.append(cand)
        by_day[day_str] = by_day.get(day_str, 0) + 1
        by_ws[ws_norm or "(unknown)"] = by_ws.get(ws_norm or "(unknown)", 0) + 1
        by_model[cand.model] = by_model.get(cand.model, 0) + 1

    if explicit_ids is not None and {c.session_id for c in candidates} != explicit_ids:
        raise ExportSelectionError("选中会话不再属于筛选范围")

    if progress is not None and not truncated:
        progress("scanning", len(target_ids), len(target_ids))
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
        skipped_count=skipped_count,
        truncated=truncated,
    )


def _safe_slug(raw: str, fallback: str) -> str:
    slug = _SAFE_SEGMENT_RE.sub("-", (raw or "").strip()).strip("-")
    return slug[:64] if slug else fallback


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _project_text_events(
    events: list[dict[str, Any]],
    red: RedactionSession,
    report: RedactReport,
    *,
    start: float | None,
    end: float | None,
    workspace: str,
) -> list[dict[str, Any]]:
    """Only logical conversation text + explicit relationship IDs; no arbitrary payloads."""
    result: list[dict[str, Any]] = []
    for ev in events:
        if not _in_window(_event_ts(ev), start, end):
            continue
        kind = ev.get("type")
        if kind not in ("message", "turn/started", "turn/completed", "llm/call", "tool/executed"):
            continue
        item: dict[str, Any] = {"type": kind, "ordinal": len(result) + 1}
        for field_name, cat in (
            ("event_id", "EVENT"),
            ("turn_id", "TURN"),
            ("call_id", "TOOLCALL"),
            ("request_id", "REQUEST"),
        ):
            if isinstance(ev.get(field_name), str):
                item[field_name] = red.alias(cat, ev[field_name])
        if kind == "message":
            msg = ev.get("message")
            if not isinstance(msg, dict) or msg.get("role") not in (
                "user",
                "assistant",
                "tool",
                "system",
            ):
                continue
            # Structured content (including attachments/base64) is not exported.
            content = msg.get("content")
            if (
                not isinstance(content, str)
                or len(content) > 65_536
                or any(len(line) > 8192 for line in content.splitlines())
            ):
                content = "[结构化或超长内容已省略]"
            # No binary inline data or tool arguments. Retain only plain
            # conversation strings, with additional export-specific ID and
            # URI/path precautions on top of the rule policy.
            if "data:" in content and ";base64," in content:
                content = "[内联附件已省略]"
            if re.search(r"[A-Za-z0-9+/]{512,}={0,2}", content):
                content = "[疑似编码附件已省略]"
            clean = redact_text(
                content,
                profile="strict",
                workspace=workspace,
                report=report,
                location="$.message.content",
                session=red,
            )
            clean = re.sub(
                r"\b\d{8}-\d{6}-[a-fA-F0-9]{6,}\b", lambda m: red.alias("SESSION", m.group()), clean
            )
            clean = re.sub(r"(?i)\b(?:https?|ssh|ftp)://[^\s<>]+", "<URL>", clean)
            item["message"] = {"role": msg["role"], "content": clean}
            if isinstance(msg.get("tool_call_id"), str):
                item["message"]["tool_call_id"] = red.alias("TOOLCALL", msg["tool_call_id"])
        result.append(item)
    return result


def _render_transcript_markdown(events: list[dict[str, Any]], *, session_label: str) -> str:
    # Indented code block preserves readable text without active links/images/HTML.
    lines = [f"# 会话正文（分析用途，非备份）：{session_label}", ""]
    for item in events:
        msg = item.get("message")
        if not isinstance(msg, dict):
            continue
        lines.extend([f"## {msg['role']}", ""])
        lines.extend("    " + line for line in msg["content"].splitlines())
        lines.append("")
    return "\n".join(lines) + "\n"


def _aux_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ExportSelectionError("辅助统计来源读取失败") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ExportSelectionError("辅助统计来源不是普通文件")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _read_scoped_aux(
    path: Path,
    *,
    allowed: set[str],
    start: float | None,
    end: float | None,
    remaining: int | None,
    deadline: float,
    choices: bool = False,
    cancelled: ExportCancelled | None = None,
) -> tuple[list[dict[str, Any]], int, tuple[int, int, int, int] | None]:
    """Read a bounded, stable auxiliary snapshot, filter before aggregation.

    Missing log is a separate coverage state; malformed, partial or changing
    logs fail closed. The same aggregate bytes are frozen by the existing plan.
    """
    before = _aux_fingerprint(path)
    if before is None:
        return [], 0, None
    if remaining is not None and before[2] > min(remaining, 32 * 1024 * 1024):
        raise ExportLimitError("辅助统计读取超限", code="MAX_READ_BYTES_EXCEEDED")
    rows: list[dict[str, Any]] = []
    consumed = 0
    try:
        with path.open("rb") as fh:
            opened = os.fstat(fh.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != before:
                raise ExportSelectionError("辅助统计来源变化，请重新预审")
            while line := (
                fh.readline(2 * 1024 * 1024 + 1) if remaining is not None else fh.readline()
            ):
                _check_cancelled(cancelled)
                consumed += len(line)
                if time.monotonic() > deadline:
                    raise ExportLimitError("辅助统计读取超时", code="DEADLINE_EXCEEDED")
                if remaining is not None and (len(line) > 2 * 1024 * 1024 or consumed > remaining):
                    raise ExportLimitError("辅助统计读取超限", code="MAX_READ_BYTES_EXCEEDED")
                if not line.endswith(b"\n"):
                    raise ExportSelectionError("辅助统计来源包含未写完事件，请重新预审")
                if not line.strip():
                    continue
                ev = json.loads(line)
                if not isinstance(ev, dict) or not isinstance(ev.get("type"), str):
                    raise ExportSelectionError("辅助统计来源含非法事件")
                sid = ev.get("session_id")
                if not isinstance(sid, str) or sid not in allowed:
                    continue
                if choices and ev.get("type") != "user/choice":
                    continue
                ts = _event_ts({"at": ev.get("at")})
                if ts is not None and _in_window(ts, start, end):
                    rows.append(ev)
                    if remaining is not None and len(rows) > 100_000:
                        raise ExportLimitError("辅助统计事件数量超限")
    except (UnicodeError, json.JSONDecodeError, RecursionError, OSError) as exc:
        raise ExportSelectionError("辅助统计来源读取或解析失败") from exc
    if _aux_fingerprint(path) != before:
        raise ExportSelectionError("辅助统计来源变化，请重新预审")
    return rows, consumed, before


def build_scoped_artifacts(
    store: SessionStore,
    selection: ExportSelection,
    *,
    rules_config: RedactRulesConfig | None = None,
    expected_sources: dict[str, str] | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    progress: ExportProgress | None = None,
    write_artifact: Callable[[str, bytes], None] | None = None,
    write_artifact_chunks: Callable[[str, Iterable[bytes]], tuple[int, str]] | None = None,
    cancelled: ExportCancelled | None = None,
) -> tuple[
    ExportPreviewResult,
    dict[str, bytes],
    dict[str, Any],
    RedactReport,
    list[str],
]:
    """确保 trace 临时文件从创建到失败、取消或完成均有明确所有权。"""
    if "execution_trace" in _normalized_sections(selection):
        from xsgent.app.audit.trace_export import StreamingChromeTraceWriter

        with StreamingChromeTraceWriter(include_cost=selection.include_cost) as writer:
            return _build_scoped_artifacts(
                store, selection, rules_config=rules_config, expected_sources=expected_sources,
                prices=prices, progress=progress, write_artifact=write_artifact,
                write_artifact_chunks=write_artifact_chunks, cancelled=cancelled,
                trace_writer=writer,
            )
    return _build_scoped_artifacts(
        store, selection, rules_config=rules_config, expected_sources=expected_sources,
        prices=prices, progress=progress, write_artifact=write_artifact,
        write_artifact_chunks=write_artifact_chunks, cancelled=cancelled,
    )


def _build_scoped_artifacts(
    store: SessionStore,
    selection: ExportSelection,
    *,
    rules_config: RedactRulesConfig | None = None,
    expected_sources: dict[str, str] | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    progress: ExportProgress | None = None,
    write_artifact: Callable[[str, bytes], None] | None = None,
    write_artifact_chunks: Callable[[str, Iterable[bytes]], tuple[int, str]] | None = None,
    cancelled: ExportCancelled | None = None,
    trace_writer: Any | None = None,
) -> tuple[
    ExportPreviewResult,
    dict[str, bytes],
    dict[str, Any],
    RedactReport,
    list[str],
]:
    """核心单次快照构建管线：供 dry-run 与 bundle 共同复用，保证口径完全一致。"""
    t0 = time.monotonic()
    deadline = (
        t0 + selection.deadline_seconds if selection.deadline_seconds is not None else math.inf
    )
    _validate_selection_policy(selection)
    sections = set(_normalized_sections(selection))

    # Fail-closed 加载脱敏规则（即使命中 0 会话也先校验配置合法性）
    cfg = rules_config if rules_config is not None else load_redact_rules_config(strict_fail=True)

    preview = preview_export_selection(store, selection, progress=progress, cancelled=cancelled)
    if (
        expected_sources is not None
        and {c.session_id: c.file_fingerprint for c in preview.sessions} != expected_sources
    ):
        raise ExportSelectionError("会话已变化，请重新预审")
    if selection.max_sessions is not None and preview.total_matched > selection.max_sessions:
        raise ExportLimitError(
            f"选中会话数（{preview.total_matched}）超过单次导出上限（{selection.max_sessions}），请缩小时间范围或减少勾选",
            code="MAX_SESSIONS_EXCEEDED",
        )

    start_ts, end_ts, start_iso, end_iso, _, tz_label = resolve_time_window(
        selection.time_from, selection.time_to, selection.timezone_name
    )
    window_tuple = (
        None
        if start_ts is None and end_ts is None
        else (
            start_ts if start_ts is not None else -math.inf,
            end_ts if end_ts is not None else math.inf,
        )
    )
    from dataclasses import replace

    # Export policy floor is non-disableable; interactive audit views remain independent.
    cfg = replace(
        cfg,
        builtins={key: True for key in cfg.builtins},
        mask_project_titles=(
            True if selection.redact_profile == "strict" else cfg.mask_project_titles
        ),
    )
    red_session = RedactionSession(
        profile=selection.redact_profile,
        config=cfg,
        adhoc_keywords=selection.adhoc_keywords,
        workspaces=[c.workspace for c in preview.sessions if c.workspace],
    )
    report = RedactReport(profile=selection.redact_profile)
    warnings = ["analysis_only", "完整事件行投影；仅选中会话的窗内辅助统计，未纳入未选子会话或附件"]
    stats_rows: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    file_hashes: dict[str, str] = {}
    session_index: list[dict[str, Any]] = []
    total_read_bytes = 0
    file_bytes = 0
    text_ids = (
        set(
            selection.text_session_ids
            if selection.text_session_ids is not None
            else selection.session_ids or ()
        )
        if selection.content_mode == "full_text"
        else set()
    )

    def put(name: str, data: bytes) -> None:
        nonlocal file_bytes
        _check_cancelled(cancelled)
        if write_artifact_chunks is not None:
            put_chunks(name, (data,))
            return
        file_bytes += len(data)
        if selection.max_zip_bytes is not None and file_bytes > selection.max_zip_bytes:
            raise ExportLimitError("未压缩输出超限", code="MAX_ZIP_BYTES_EXCEEDED")
        file_hashes[name] = _sha256_bytes(data)
        if write_artifact is None:
            files[name] = data
        else:
            write_artifact(name, data)

    def put_chunks(name: str, chunks: Iterable[bytes]) -> None:
        nonlocal file_bytes
        _check_cancelled(cancelled)
        if write_artifact_chunks is not None:
            written, digest_hex = write_artifact_chunks(name, chunks)
            file_bytes += written
            if selection.max_zip_bytes is not None and file_bytes > selection.max_zip_bytes:
                raise ExportLimitError("未压缩输出超限", code="MAX_ZIP_BYTES_EXCEEDED")
            file_hashes[name] = digest_hex
            return
        buf = bytearray()
        for chunk in chunks:
            _check_cancelled(cancelled)
            buf.extend(chunk)
        put(name, bytes(buf))

    def dump(value: Any) -> bytes:
        return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
            "utf-8"
        )

    final_fingerprints = {}
    selected_audits: list[dict[str, Any]] = []
    all_selected_events: list[dict[str, Any]] = []
    logical_requests: list[dict[str, Any]] = []
    from xsgent.app.audit.root_cause import extract_logical_requests

    price_snapshot = (
        (effective_model_prices() if prices is None else dict(prices))
        if selection.include_cost
        else {}
    )
    allowed_session_ids: set[str] = {cand.session_id for cand in preview.sessions}
    for index, cand in enumerate(preview.sessions):
        _check_cancelled(cancelled)
        if progress is not None:
            progress("redacting", index, len(preview.sessions))
        final_fingerprints[cand.session_id] = store.fingerprint(cand.session_id)
        events, fingerprint, size = _read_snapshot(
            store,
            cand.session_id,
            remaining=(
                selection.max_read_bytes - total_read_bytes
                if selection.max_read_bytes is not None
                else None
            ),
            deadline=deadline,
            cancelled=cancelled,
        )
        if fingerprint != cand.file_fingerprint:
            raise ExportSelectionError("会话在导出期间变化，请重新预审")
        total_read_bytes += size
        selected_events = [
            ev
            for ev in events
            if ev.get("type") == "meta" or _in_window(_event_ts(ev), start_ts, end_ts)
        ]
        audit_doc = build_session_audit(
            store,
            cand.session_id,
            include_children=False,
            source_events=selected_events,
            prices=price_snapshot,
        )
        if "rsi" in sections:
            selected_audits.append(audit_doc)
            logical_requests.extend(extract_logical_requests(cand.session_id, selected_events))
        if "harness" in sections:
            # Lifecycle summaries do not consume conversational messages or
            # model payloads. Keep only the trace event families they read.
            all_selected_events.extend(
                {**ev, "session_id": cand.session_id}
                for ev in selected_events
                if ev.get("type") in _LIFECYCLE_TYPES
                and (
                    ev.get("type") != "tool/executed"
                    or (isinstance(ev.get("cmd"), dict) and ev["cmd"].get("output_compacted"))
                )
            )
        projected = project_session_stats_only(
            audit_doc,
            session=red_session,
            profile=selection.redact_profile,
            include_cost=selection.include_cost,
        )
        stats_rows.append(projected)
        day_dir = (
            red_session.alias("DAY", cand.day)
            if selection.redact_profile == "strict"
            else _safe_slug(cand.day, "unknown-day")
        )
        ws_dir = red_session.alias("WS", cand.workspace or "unknown")
        sess_dir = red_session.alias("SESSION", cand.session_id)
        if trace_writer is not None:
            # Stream trace events session-by-session to disk without accumulating RAM.
            trace_writer.write_session(
                sess_dir,
                selected_events,
                alias_fn=red_session.alias,
                prices=price_snapshot,
                check_cancelled=lambda: _check_cancelled(cancelled),
                pid_offset=index,
            )
        base_dir = f"hierarchy/{day_dir}/{ws_dir}/{sess_dir}"
        sess_files: list[str] = []
        if "model" in sections:
            sess_files.extend([f"{base_dir}/metrics.json", f"{base_dir}/report.md"])
            put(sess_files[0], dump(projected))
            model_label = projected["session"]["model"] or (
                "多模型（见 metrics.json）"
                if len(projected["usage"].get("by_model", {})) > 1
                else "未知"
            )
            put(
                sess_files[1],
                (
                    f"# 会话统计摘要：{sess_dir}\n\n"
                    f"- 工作区：{ws_dir}\n- 模型：{model_label}\n"
                    f"- 总 Tokens：{projected['usage'].get('total_tokens')}\n"
                    f"- 健康评分：{projected['diagnostics'].get('health_score')}\n"
                ).encode(),
            )
        is_text_empty = False
        if cand.session_id in text_ids:
            text = _project_text_events(
                events, red_session, report, start=start_ts, end=end_ts, workspace=cand.workspace
            )
            is_text_empty = len(text) == 0
            ev_path, md_path = f"{base_dir}/events.jsonl", f"{base_dir}/transcript.md"
            put_chunks(
                ev_path,
                ((json.dumps(e, ensure_ascii=False) + "\n").encode("utf-8") for e in text),
            )
            put(md_path, _render_transcript_markdown(text, session_label=sess_dir).encode("utf-8"))
            sess_files.extend([ev_path, md_path])
        session_index.append(
            {
                "session_alias": sess_dir,
                "workspace_alias": ws_dir,
                "day": day_dir,
                **(
                    {"model": red_session.alias("MODEL", cand.model)} if "model" in sections else {}
                ),
                "files": sess_files,
                "partial_boundary": window_tuple is not None,
                "text_projection": cand.session_id in text_ids,
                "text_empty": is_text_empty,
            }
        )

        if progress is not None:
            progress("redacting", index + 1, len(preview.sessions))

    if progress is not None:
        progress("summarizing", len(preview.sessions), len(preview.sessions))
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
    # 专用白名单投影：严格限定在已选 session_ids 与时间窗内，零自由文本
    from xsgent.agent.choices import choice_history_path
    from xsgent.agent.trace_audit import build_lifecycle_traces_audit, trace_audit_path
    from xsgent.app.audit.rsi import compute_rsi_from_audits

    choice_path, trace_path = choice_history_path(), trace_audit_path()
    if "rsi" in sections:
        rsi_projected = project_rsi_stats_only(
            compute_rsi_from_audits(
                selected_audits,
                since_days=None,
                logical_requests=logical_requests,
                prices=price_snapshot if selection.include_cost else None,
            ),
            include_cost=selection.include_cost,
            session=red_session,
        )
        put("summary/rsi.json", dump(rsi_projected))
    scoped_choices: list[dict[str, Any]] = []
    choice_fp = trace_fp = None
    if "user" in sections:
        scoped_choices, choice_bytes, choice_fp = _read_scoped_aux(
            choice_path,
            allowed=allowed_session_ids,
            start=start_ts,
            end=end_ts,
            remaining=(
                selection.max_read_bytes - total_read_bytes
                if selection.max_read_bytes is not None
                else None
            ),
            deadline=deadline,
            choices=True,
            cancelled=cancelled,
        )
        total_read_bytes += choice_bytes
        choices_projected = project_choices_stats_only(scoped_choices)
        choices_projected["source_coverage"] = "observed" if choice_fp is not None else "unknown"
        put("summary/choices.json", dump(choices_projected))
    if "harness" in sections:
        scoped_global_traces, trace_bytes, trace_fp = _read_scoped_aux(
            trace_path,
            allowed=allowed_session_ids,
            start=start_ts,
            end=end_ts,
            remaining=(
                selection.max_read_bytes - total_read_bytes
                if selection.max_read_bytes is not None
                else None
            ),
            deadline=deadline,
            cancelled=cancelled,
        )
        total_read_bytes += trace_bytes
        traces_projected = project_traces_stats_only(
            build_lifecycle_traces_audit(
                session_events=all_selected_events,
                choice_events=scoped_choices,
                global_events=scoped_global_traces,
                since_days=None,
            )
        )
        if "user" not in sections:
            # Choice outcomes belong to the optional user section, even when
            # the lifecycle projector includes them for a complete report.
            traces_projected.pop("suggestions", None)
        traces_projected["global_source_coverage"] = (
            "observed" if trace_fp is not None else "unknown"
        )
        put("summary/traces.json", dump(traces_projected))

    known_costs = [
        row["cost"]["known_cost_usd"]
        for row in stats_rows
        if isinstance(row.get("cost"), dict) and row["cost"].get("known_cost_usd") is not None
    ]
    priced_sessions = sum(
        1
        for row in stats_rows
        if isinstance(row.get("cost"), dict)
        and row["cost"].get("cost_coverage") in ("complete", "partial")
    )
    if not selection.include_cost:
        cost_cov = "omitted"
    elif not stats_rows:
        cost_cov = "unknown"
    elif priced_sessions == len(stats_rows) and all(
        row["cost"].get("cost_coverage") == "complete" for row in stats_rows
    ):
        cost_cov = "complete"
    elif priced_sessions > 0:
        cost_cov = "partial"
    elif all(row["cost"].get("cost_coverage") == "unpriced" for row in stats_rows):
        cost_cov = "unpriced"
    else:
        cost_cov = "unknown"
    cost_summary = {
        "known_cost_usd": round(sum(known_costs), 6) if cost_cov == "complete" else None,
        "known_cost_usd_partial": round(sum(known_costs), 6) if known_costs else None,
        "priced_sessions": priced_sessions,
        "unpriced_sessions": sum(
            row.get("cost", {}).get("cost_coverage") == "unpriced" for row in stats_rows
        ),
        "unknown_sessions": sum(
            row.get("cost", {}).get("cost_coverage") == "unknown" for row in stats_rows
        ),
        "coverage": cost_cov,
    }

    projections: dict[str, str] = {}
    if "rsi" in sections:
        projections["rsi"] = "summary/rsi.json"
    if "user" in sections:
        projections["choices"] = "summary/choices.json"
    if "harness" in sections:
        projections["traces"] = "summary/traces.json"
    if trace_writer is not None:
        trace_summary_doc = trace_writer.finish()
        put_chunks("traces/execution_trace.chrome.json", trace_writer.iter_bytes())
        put("traces/trace_summary.json", dump(trace_summary_doc))
        projections["execution_trace"] = "traces/execution_trace.chrome.json"
        projections["trace_summary"] = "traces/trace_summary.json"
    summary = {
        "content_mode": "stats_only",
        "session_count": len(stats_rows),
        "included_sections": [s for s in VALID_EXPORT_SECTIONS if s in sections],
        **({"usage": totals, "sessions": stats_rows} if "model" in sections else {}),
        **({"cost": cost_summary} if selection.include_cost else {}),
        "projections": projections,
        "coverage": {
            "model": "projected_allowlist" if "model" in sections else "omitted",
            "rsi": "projected_allowlist" if "rsi" in sections else "omitted",
            "choices": "projected_allowlist" if "user" in sections else "omitted",
            "traces": "projected_allowlist" if "harness" in sections else "omitted",
            "execution_trace": (
                "projected_allowlist" if "execution_trace" in sections else "omitted"
            ),
            "cost": cost_cov,
        },
    }
    put("summary/audit-multi.json", dump(summary))
    put(
        "summary/audit-multi.md",
        (
            f"# 作用域统计摘要\n\n- 会话数：{len(stats_rows)}\n"
            + (f"- 总 Tokens：{totals['total_tokens']}\n" if "model" in sections else "")
        ).encode(),
    )

    if time.monotonic() > deadline:
        raise ExportLimitError("导出耗时超过上限", code="DEADLINE_EXCEEDED")
    if ("user" in sections and _aux_fingerprint(choice_path) != choice_fp) or (
        "harness" in sections and _aux_fingerprint(trace_path) != trace_fp
    ):
        raise ExportSelectionError("辅助统计来源变化，请重新预审")
    if any(store.fingerprint(sid) != fp for sid, fp in final_fingerprints.items()):
        raise ExportSelectionError("会话在导出期间变化，请重新预审")
    manifest = {
        "schema_version": "2.0",
        "kind": "scoped_hierarchical_bundle",
        "content_mode": selection.content_mode,
        "included_sections": [s for s in VALID_EXPORT_SECTIONS if s in sections],
        "analysis_only": True,
        "coverage": {
            "complete_event_lines_only": True,
            "unselected_sources": "omitted",
            "choices": ("observed" if choice_fp is not None else "unknown")
            if "user" in sections
            else "omitted",
            "traces": ("observed" if trace_fp is not None else "unknown")
            if "harness" in sections
            else "omitted",
            "execution_trace": (
                "projected_allowlist" if "execution_trace" in sections else "omitted"
            ),
            "cost": cost_cov,
        },
        "scope": {
            "windowed": window_tuple is not None,
            "from": start_iso if selection.redact_profile == "standard" else None,
            "to": end_iso if selection.redact_profile == "standard" else None,
            "timezone": tz_label if selection.redact_profile == "standard" else None,
            "session_count": len(session_index),
            "empty_text_session_count": sum(
                1 for s in session_index if s.get("text_projection") and s.get("text_empty")
            ),
        },
        "redaction": report.to_dict(),
        "sessions": session_index,
        "warnings": warnings,
        "sha256": dict(sorted(file_hashes.items())),
    }
    return preview, files, manifest, report, warnings


def dry_run_scoped_export(
    store: SessionStore,
    selection: ExportSelection,
    *,
    rules_config: RedactRulesConfig | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
) -> ExportDryRunResult:
    """阶段二干跑预审：完整运行脱敏管线并返回命中统计与体量估算，不落盘、不输出明文。"""
    preview, files, _manifest, report, warnings = build_scoped_artifacts(
        store, selection, rules_config=rules_config, prices=prices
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
    expected_sources: dict[str, str] | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    progress: ExportProgress | None = None,
    cancelled: ExportCancelled | None = None,
) -> ExportBundleResult:
    """阶段二正式导出：生成层级 ZIP 审计包（带 ``manifest.json`` 与 SHA-256 清单）。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    mode_tag = "stats" if selection.content_mode == "stats_only" else "full"
    filename = f"xsgent-audit-{mode_tag}-{stamp}.zip"
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".xsgent-audit-", dir=out_path.parent if out_path else None)
    os.close(fd)
    tmp = Path(temp)
    zip_data = None
    written_path = None
    try:
        # Separate the privacy/aggregation phase from compression. The staging
        # directory is owner-private, contains ONLY already projected/redacted
        # artifacts and is cleaned on success, failure or cancellation.
        with tempfile.TemporaryDirectory(prefix=".audit-redacted-", dir=tmp.parent) as stage:
            staged: dict[str, Path] = {}
            uncompressed_bytes = 0

            def write_artifact_chunks(name: str, chunks: Iterable[bytes]) -> tuple[int, str]:
                nonlocal uncompressed_bytes
                if name in staged:
                    raise ExportSelectionError("脱敏包内成员重复")
                # Local staging names do not derive from source or archive paths.
                path = Path(stage) / str(len(staged))
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                written = 0
                digest = hashlib.sha256()
                try:
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in chunks:
                            _check_cancelled(cancelled)
                            if not chunk:
                                continue
                            written += len(chunk)
                            uncompressed_bytes += len(chunk)
                            if (
                                selection.max_zip_bytes is not None
                                and uncompressed_bytes > selection.max_zip_bytes
                            ):
                                raise ExportLimitError(
                                    "未压缩输出超限", code="MAX_ZIP_BYTES_EXCEEDED"
                                )
                            digest.update(chunk)
                            handle.write(chunk)
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
                staged[name] = path
                return written, digest.hexdigest()

            preview, _, manifest, report, warnings = build_scoped_artifacts(
                store,
                selection,
                rules_config=rules_config,
                expected_sources=expected_sources,
                prices=prices,
                progress=progress,
                write_artifact_chunks=write_artifact_chunks,
                cancelled=cancelled,
            )
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
            _, manifest_digest = write_artifact_chunks("manifest.json", (manifest_bytes,))
            hashes = {**manifest["sha256"], "manifest.json": manifest_digest}
            names = sorted(staged)
            if progress is not None:
                progress("packaging", 0, len(names))
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for index, name in enumerate(names):
                    _check_cancelled(cancelled)
                    path = staged[name]
                    info = zipfile.ZipInfo(name)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o600 << 16
                    info.file_size = path.stat().st_size
                    digest = hashlib.sha256()
                    # Streaming compression avoids reading entire members or
                    # the whole ZIP into memory and handles large ZIP64 files.
                    with path.open("rb") as source, zf.open(info, "w") as target:
                        while chunk := source.read(1024 * 1024):
                            _check_cancelled(cancelled)
                            digest.update(chunk)
                            target.write(chunk)
                    if digest.hexdigest() != hashes[name]:
                        raise ExportSelectionError("脱敏临时文件变化，请重新生成")
                    # Reclaim the uncompressed copy as soon as it is packed.
                    path.unlink()
                    if progress is not None:
                        progress("packaging", index + 1, len(names))
        if selection.max_zip_bytes is not None and tmp.stat().st_size > selection.max_zip_bytes:
            raise ExportLimitError("生成包超限", code="MAX_ZIP_BYTES_EXCEEDED")
        _check_cancelled(cancelled)
        if return_bytes:
            zip_data = tmp.read_bytes()
        if out_path is not None:
            os.replace(tmp, out_path)
            written_path = out_path
            filename = out_path.name
    finally:
        tmp.unlink(missing_ok=True)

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
    "cleanup_orphan_audit_temp_dirs",
    "dry_run_scoped_export",
    "preview_export_selection",
    "resolve_time_window",
]
