"""审计包导出器：json / md / html / bundle（设计 0010 §6）。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.session import SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.charts_html import render_audit_html, render_multi_html
from xsgent.app.audit.charts_text import format_audit_text, format_multi_text
from xsgent.app.audit.redact import (
    RedactProfile,
    RedactReport,
    dry_run_scan,
    redact_obj,
    redact_text,
)
from xsgent.config import ModelPrice, xsgent_home

ExportFormat = Literal["json", "md", "html", "bundle"]


def default_audit_filename(session_id: str, fmt: ExportFormat) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    ext = "tar.gz" if fmt == "bundle" else fmt
    return f"audit-{session_id}-{stamp}.{ext}"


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


def prepare_export_audit(
    store: SessionStore,
    session_id: str,
    *,
    profile: RedactProfile = "standard",
    price: ModelPrice | None = None,
    include_messages: bool = False,
    correlate_runtime_log: bool = False,
) -> tuple[dict[str, Any], RedactReport]:
    raw = build_session_audit(
        store,
        session_id,
        price=price,
        include_messages=include_messages,
        correlate_runtime_log=correlate_runtime_log,
    )
    ws = raw["session"].get("cwd") or ""
    report = RedactReport(profile=profile)
    cleaned = redact_obj(raw, profile=profile, workspace=ws, report=report)
    cleaned["redaction"] = report.to_dict()
    return cleaned, report


def redact_audit_payload(
    payload: dict[str, Any],
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
) -> tuple[dict[str, Any], RedactReport]:
    """对跨会话审计或 RSI 报告执行统一脱敏（默认 standard，Fail-closed）。"""
    ws = workspace or str((payload.get("scope") or {}).get("cwd") or payload.get("cwd") or "")
    report = RedactReport(profile=profile)
    cleaned = redact_obj(payload, profile=profile, workspace=ws, report=report)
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
) -> dict[str, Any]:
    """导出单会话审计包；``dry_run=True`` 仅做脱敏预审不写盘。"""
    if dry_run:
        raw = build_session_audit(
            store,
            session_id,
            price=price,
            include_messages=include_messages,
            correlate_runtime_log=correlate_runtime_log,
        )
        scan = dry_run_scan(raw, profile=profile, workspace=raw["session"].get("cwd") or "")
        return {"dry_run": True, "redaction": scan.to_dict(), "output": None}

    audit, report = prepare_export_audit(
        store,
        session_id,
        profile=profile,
        price=price,
        include_messages=include_messages or fmt == "bundle",
        correlate_runtime_log=correlate_runtime_log,
    )
    target = out_path if out_path is not None else Path(default_audit_filename(session_id, fmt))
    target.parent.mkdir(parents=True, exist_ok=True)
    ws = audit["session"].get("cwd") or ""

    if fmt == "json":
        target.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif fmt == "md":
        target.write_text(render_audit_markdown(audit), encoding="utf-8")
    elif fmt == "html":
        target.write_text(render_audit_html(audit), encoding="utf-8")
    elif fmt == "bundle":
        manifest_files: dict[str, str] = {}
        with tarfile.open(target, "w:gz") as tf:
            _tar_add_bytes(
                tf,
                "audit.json",
                (json.dumps(audit, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                manifest_files,
            )
            _tar_add_bytes(
                tf, "audit.md", render_audit_markdown(audit).encode("utf-8"), manifest_files
            )
            _tar_add_bytes(
                tf, "audit.html", render_audit_html(audit).encode("utf-8"), manifest_files
            )

            # 主会话与子会话脱敏 JSONL
            main_path = store.path_for(session_id)
            if main_path.is_file():
                red = redact_text(
                    main_path.read_text(encoding="utf-8", errors="replace"),
                    profile=profile,
                    workspace=ws,
                )
                _tar_add_bytes(
                    tf, f"sessions/{session_id}.jsonl", red.encode("utf-8"), manifest_files
                )
            for child in audit["subagents"]["tree"]:
                cid = str(child.get("child_id") or "")
                try:
                    cp = store.path_for(cid)
                except Exception:
                    continue
                if cp.is_file():
                    red = redact_text(
                        cp.read_text(encoding="utf-8", errors="replace"),
                        profile=profile,
                        workspace=ws,
                    )
                    _tar_add_bytes(tf, f"sessions/{cid}.jsonl", red.encode("utf-8"), manifest_files)

            # 留底与蜂群目录
            side_dir = main_path.with_suffix("")
            for sub in ("branches", "swarm", "tool-outputs"):
                sdir = side_dir / sub
                if not sdir.is_dir():
                    continue
                for f in sorted(sdir.iterdir()):
                    if f.is_file():
                        red = redact_text(
                            f.read_text(encoding="utf-8", errors="replace"),
                            profile=profile,
                            workspace=ws,
                        )
                        _tar_add_bytes(tf, f"{sub}/{f.name}", red.encode("utf-8"), manifest_files)

            # 过滤后的运行日志片段
            log_file = xsgent_home() / "logs" / "xsgent.log"
            if log_file.is_file():
                matched = [
                    line
                    for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    if session_id in line
                ][-500:]
                if matched:
                    red = redact_text("\n".join(matched) + "\n", profile=profile, workspace=ws)
                    _tar_add_bytes(
                        tf, "logs/xsgent-filtered.log", red.encode("utf-8"), manifest_files
                    )

            manifest = {
                "schema_version": "1.0",
                "session_id": session_id,
                "exported_at": audit["exported_at"],
                "redaction": report.to_dict(),
                "sha256": manifest_files,
            }
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode(
                "utf-8"
            )
            info = tarfile.TarInfo(name="manifest.json")
            info.size = len(manifest_bytes)
            info.mtime = int(datetime.now().timestamp())
            tf.addfile(info, io.BytesIO(manifest_bytes))

    return {"dry_run": False, "output": str(target), "format": fmt, "redaction": report.to_dict()}


_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def export_multi_bundle(
    multi_doc: dict[str, Any],
    *,
    out_path: Path | None = None,
    since_tag: str = "all",
) -> dict[str, Any]:
    """将跨会话审计报告打包为 `.zip`（含 json / html / md / manifest.json）。"""
    safe_tag = _SAFE_TAG_RE.sub("-", (since_tag or "all").strip()).strip("-") or "all"
    target = out_path if out_path is not None else Path(f"audit-multi-{safe_tag}.zip")
    target.parent.mkdir(parents=True, exist_ok=True)

    json_bytes = (json.dumps(multi_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    html_bytes = render_multi_html(multi_doc).encode("utf-8")
    md_bytes = (format_multi_text(multi_doc, by_model=True) + "\n").encode("utf-8")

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

    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        zf.writestr("manifest.json", manifest_bytes)

    return {
        "dry_run": False,
        "output": str(target),
        "format": "bundle",
        "redaction": multi_doc.get("redaction") or {},
    }
