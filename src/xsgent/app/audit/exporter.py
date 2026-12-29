"""审计包导出器：json / md / html / bundle（设计 0010 §6 / 设计 0044 §44-A）。"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.session import SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.charts_text import format_audit_text
from xsgent.app.audit.redact import (
    RedactionSession,
    RedactProfile,
    RedactReport,
    project_session_stats_only,
    redact_obj,
)
from xsgent.config import ModelPrice

ExportFormat = Literal["json", "md", "html", "bundle"]


def default_audit_filename(session_id: str, fmt: ExportFormat) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    ext = "tar.gz" if fmt == "bundle" else fmt
    return f"audit-SESSION-{stamp}.{ext}"


def render_audit_markdown(audit: dict[str, Any]) -> str:
    """将脱敏后的审计文档渲染为 Markdown（适配 PR/周报/知识库沉淀）。"""
    sess = audit["session"]
    meta_lines = [
        f"- 会话 ID：`{sess['id']}`",
        f"- 完整度：`{audit['data_completeness']}`",
        f"- 健康评分：**{audit['diagnostics']['health_score']}/100**"
        if audit["diagnostics"].get("health_score") is not None
        else "- 健康评分：**—**",
        f"- 脱敏档位：`{(audit.get('redaction') or {}).get('profile', 'standard')}`",
    ]
    if sess.get("task_archetype"):
        meta_lines.append(f"- 任务类型：`{sess['task_archetype']}`")
    ver = sess.get("xsgent_version")
    sha = sess.get("harness_git_sha")
    if (ver and str(ver) != "unknown") or sha:
        ver_str = f"{ver or 'unknown'}" + (f"@{sha}" if sha else "")
        meta_lines.append(f"- Harness 版本：`{ver_str}`")
    lines = [
        f"# 会话审计报告：{sess.get('title') or sess['id']}",
        "",
        *meta_lines,
        "",
        "```text",
        format_audit_text(audit, full=True),
        "```",
    ]
    if audit.get("messages"):
        lines.extend(["", "## 对话正文", ""])
        for item in audit["messages"]:
            msg = item.get("message") if isinstance(item, dict) else None
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            content = msg.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            lines.extend([f"### {role}", "", text or "（空）", ""])
    return "\n".join(lines) + "\n"


def _enforce_redaction_gate(profile: RedactProfile, allow_unredacted: bool) -> None:
    if profile == "none" and not allow_unredacted:
        raise ValueError("未显式授权禁止使用 profile='none'（需 allow_unredacted=True）")


def prepare_export_audit(
    store: SessionStore,
    session_id: str,
    *,
    profile: RedactProfile = "standard",
    price: ModelPrice | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    include_messages: bool = False,
    correlate_runtime_log: bool = False,
    allow_unredacted: bool = False,
    stats_only: bool = False,
    session: RedactionSession | None = None,
) -> tuple[dict[str, Any], RedactReport]:
    _enforce_redaction_gate(profile, allow_unredacted)
    raw = build_session_audit(
        store,
        session_id,
        price=price,
        prices=prices,
        include_messages=(include_messages and not stats_only),
        correlate_runtime_log=correlate_runtime_log,
    )
    ws = raw["session"].get("cwd") or ""
    red_session = session or (
        RedactionSession(profile=profile, workspaces=[ws] if ws else [])
        if profile != "none"
        else None
    )
    report = RedactReport(profile=profile)
    payload: dict[str, Any] = (
        project_session_stats_only(raw, session=red_session, profile=profile) if stats_only else raw
    )
    cleaned = redact_obj(
        payload,
        profile=profile,
        workspace=ws,
        report=report,
        session=red_session,
    )
    cleaned["redaction"] = report.to_dict()
    return cleaned, report


def redact_audit_payload(
    payload: dict[str, Any],
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    allow_unredacted: bool = False,
    session: RedactionSession | None = None,
) -> tuple[dict[str, Any], RedactReport]:
    """对跨会话审计或 RSI 报告执行统一脱敏（默认 standard，Fail-closed）。"""
    _enforce_redaction_gate(profile, allow_unredacted)
    ws = workspace or str((payload.get("scope") or {}).get("cwd") or payload.get("cwd") or "")
    red_session = session or (
        RedactionSession(profile=profile, workspaces=[ws] if ws else [])
        if profile != "none"
        else None
    )
    report = RedactReport(profile=profile)
    cleaned = redact_obj(
        payload,
        profile=profile,
        workspace=ws,
        report=report,
        session=red_session,
    )
    cleaned["redaction"] = report.to_dict()
    return cleaned, report


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tar_add_bytes(tf: tarfile.TarFile, name: str, data: bytes, manifest: dict[str, str]) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mtime = int(datetime.now().timestamp())
    tf.addfile(info, io.BytesIO(data))
    manifest[name] = _sha256_bytes(data)


def export_session_audit(
    store: SessionStore,
    session_id: str,
    *,
    fmt: ExportFormat = "json",
    out_path: Path | None = None,
    profile: RedactProfile = "standard",
    price: ModelPrice | None = None,
    include_messages: bool = False,
    correlate_runtime_log: bool = False,
    dry_run: bool = False,
    allow_unredacted: bool = False,
    stats_only: bool = False,
) -> dict[str, Any]:
    """Legacy formats use the same explicit typed scoped export boundary.

    The local audit view can keep its richer report; an exported artifact may
    not inherit its raw fields, sidecars, implicit children, or global log.
    """
    from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_artifacts

    _enforce_redaction_gate(profile, allow_unredacted)
    if profile == "none":
        raise ValueError("旧导出已禁用不脱敏模式；请使用本地原始会话查看功能")
    selection = ExportSelection(
        session_ids=[session_id],
        redact_profile=profile,
        content_mode="full_text" if include_messages and not stats_only else "stats_only",
        include_archived=True,
        include_subagents=True,
    )
    _, files, manifest, report, _ = build_scoped_artifacts(store, selection)
    if dry_run:
        return {"dry_run": True, "redaction": report.to_dict(), "output": None}
    metrics_name = next(name for name in files if name.endswith("/metrics.json"))
    report_name = next(name for name in files if name.endswith("/report.md"))
    doc = json.loads(files[metrics_name])
    md = files[report_name].decode()
    text = next((data for name, data in files.items() if name.endswith("/transcript.md")), None)
    events = next((data for name, data in files.items() if name.endswith("/events.jsonl")), None)
    if text is not None:
        md += "\n" + text.decode()
    if events is not None:
        doc["text_projection"] = [json.loads(line) for line in events.splitlines() if line]
    doc["redaction"] = report.to_dict()
    doc["analysis_only"] = True
    payload = {
        "audit.json": (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode(),
        "audit.md": md.encode(),
        "audit.html": _safe_html(md),
    }
    if events is not None:
        payload["sessions/SESSION_001.jsonl"] = events
    target = out_path or Path(default_audit_filename(session_id, fmt))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".xsgent-audit-", dir=target.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        if fmt == "bundle":
            manifest_files: dict[str, str] = {}
            with tarfile.open(tmp, "w:gz") as tf:
                for entry, data in payload.items():
                    _tar_add_bytes(tf, entry, data, manifest_files)
                bundle_manifest = {
                    "schema_version": "2.0",
                    "analysis_only": True,
                    "session_id": "SESSION_001",
                    "content_mode": selection.content_mode,
                    "redaction": report.to_dict(),
                    "sha256": manifest_files,
                    "coverage": manifest["coverage"],
                }
                raw = (json.dumps(bundle_manifest, ensure_ascii=False, indent=2) + "\n").encode()
                _tar_add_bytes(tf, "manifest.json", raw, {})
        elif fmt in ("json", "md", "html"):
            tmp.write_bytes(payload[f"audit.{fmt}"])
        else:
            raise ValueError("不支持的审计格式")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return {"dry_run": False, "output": str(target), "format": fmt, "redaction": report.to_dict()}


def write_private_audit_text(target: Path, content: str) -> None:
    data = content.encode("utf-8")
    if len(data) > 64 * 1024 * 1024:
        raise ValueError("审计报告超限")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".xsgent-audit-", dir=target.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _safe_html(text: str) -> bytes:
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;">'
        "<title>审计统计（分析用途）</title><pre>" + html.escape(text) + "</pre></html>"
    ).encode()


def project_multi_stats_only(
    multi_doc: dict[str, Any], *, profile: RedactProfile = "strict"
) -> dict[str, Any]:
    """Re-project legacy callers; distrust arbitrary data even if already redacted."""
    import math

    alias = RedactionSession(profile=profile)

    def metric(value: Any) -> int | float | None:
        return (
            value if (type(value) in (int, float) and math.isfinite(value) and value >= 0) else None
        )

    rows = []
    for raw in multi_doc.get("sessions", []):
        if not isinstance(raw, dict):
            continue
        # Scoped summary rows have their own typed metrics; legacy summaries
        # contain flat rows. Re-project both without trusting source strings.
        if isinstance(raw.get("session"), dict):
            rows.append(project_session_stats_only(raw, session=alias, profile=profile))
            continue
        sid = raw.get("id")
        if not isinstance(sid, str):
            continue
        rows.append(
            {
                "session": {"id": alias.alias("SESSION", sid)},
                "usage": {"total_tokens": metric(raw.get("tokens"))},
                "diagnostics": {"health_score": metric(raw.get("health_score"))},
                "timing": {"active_ms": metric(raw.get("active_ms"))},
                "tools": {
                    "commands": metric(raw.get("cmd_total")),
                    "failed_commands": metric(raw.get("cmd_failed")),
                },
            }
        )
    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "analysis_only": True,
        "scope": {"session_count": len(rows)},
        "sessions": rows,
        "coverage": {"rsi": "omitted", "choices": "omitted", "traces": "omitted"},
        "redaction": RedactReport(profile=profile).to_dict(),
    }


def render_multi_stats_text(doc: dict[str, Any]) -> str:
    return (
        "# 跨会话安全统计摘要\n\n"
        + "\n".join(
            f"- {row['session']['id']}：{row.get('usage', {}).get('total_tokens')} Tokens"
            for row in doc["sessions"]
        )
        + "\n"
    )


def render_multi_stats_html(doc: dict[str, Any]) -> str:
    return _safe_html(render_multi_stats_text(doc)).decode()


_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def export_multi_bundle(
    multi_doc: dict[str, Any],
    *,
    out_path: Path | None = None,
    since_tag: str = "all",
) -> dict[str, Any]:
    """将跨会话审计报告打包为 `.zip`（含 json / html / md / manifest.json）。"""
    safe_tag = since_tag if re.fullmatch(r"(?:all|[0-9]{1,4}[dh]?)", since_tag) else "all"
    target = out_path if out_path is not None else Path(f"audit-multi-{safe_tag}.zip")
    target.parent.mkdir(parents=True, exist_ok=True)

    multi_doc = project_multi_stats_only(multi_doc)
    json_bytes = (json.dumps(multi_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    html_bytes = render_multi_stats_html(multi_doc).encode("utf-8")
    md_bytes = render_multi_stats_text(multi_doc).encode("utf-8")

    files = {
        "audit-multi.json": json_bytes,
        "audit-multi.html": html_bytes,
        "audit-multi.md": md_bytes,
    }
    manifest = {
        "schema_version": "1.0",
        "kind": "multi",
        "scope": multi_doc.get("scope") or {},
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "redaction": multi_doc.get("redaction") or {},
        "sha256": {name: _sha256_bytes(data) for name, data in files.items()},
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    if sum(map(len, files.values())) + len(manifest_bytes) > 64 * 1024 * 1024:
        raise ValueError("审计报告超限")
    fd, temp_name = tempfile.mkstemp(prefix=".xsgent-audit-", dir=target.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in files.items():
                zf.writestr(name, data)
            zf.writestr("manifest.json", manifest_bytes)
        if temp_path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("审计压缩包超限")
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)

    return {
        "dry_run": False,
        "output": str(target),
        "format": "bundle",
        "redaction": multi_doc.get("redaction") or {},
    }
