"""会话日志审计、脱敏、审核、图表与 RSI 分析包（设计 0010 / 0044，L3 应用服务层）。"""

from xsgent.app.audit.aggregator import (
    build_multi_session_audit,
    build_session_audit,
    classify_task_archetype,
    parse_since_days,
)
from xsgent.app.audit.charts_html import render_audit_html, render_multi_html
from xsgent.app.audit.charts_text import format_audit_text, format_multi_text
from xsgent.app.audit.cohort import (
    build_cohort_comparison,
    compare_cohorts,
    format_cohort_text,
)
from xsgent.app.audit.context_roi import diff_context_snapshots
from xsgent.app.audit.exporter import (
    ExportFormat,
    default_audit_filename,
    export_session_audit,
    prepare_export_audit,
    redact_audit_payload,
    render_audit_markdown,
)
from xsgent.app.audit.profiling import (
    EVIDENCE_PACK_SCHEMA_VERSION,
    build_sanitized_evidence_pack,
    find_evidence_pack_leaks,
    merge_intervals,
    profile_execution_spans,
)
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactConfigError,
    RedactionSession,
    RedactProfile,
    RedactReport,
    RedactRevisionConflictError,
    RedactRulesConfig,
    dry_run_scan,
    load_redact_rules_config,
    project_session_stats_only,
    redact_obj,
    redact_text,
    save_redact_rules_config,
    validate_safe_regex,
)
from xsgent.app.audit.review import append_review_entry, load_review, run_llm_review
from xsgent.app.audit.rsi import build_rsi_report, format_rsi_markdown
from xsgent.app.audit.scoped_export import (
    ContentMode,
    ExportBundleResult,
    ExportDryRunResult,
    ExportLimitError,
    ExportPreviewResult,
    ExportSelection,
    ExportSelectionError,
    SessionCandidate,
    build_scoped_export_bundle,
    dry_run_scoped_export,
    preview_export_selection,
)
from xsgent.app.audit.sensors import evaluate_findings
from xsgent.app.audit.to_eval import generate_eval_skeleton
from xsgent.app.audit.view_model import (
    build_audit_view_model,
    build_multi_audit_view_model,
)

__all__ = [
    "EVIDENCE_PACK_SCHEMA_VERSION",
    "ContentMode",
    "ExportBundleResult",
    "ExportDryRunResult",
    "ExportFormat",
    "ExportLimitError",
    "ExportPreviewResult",
    "ExportSelection",
    "ExportSelectionError",
    "KeywordRule",
    "RedactConfigError",
    "RedactProfile",
    "RedactReport",
    "RedactRevisionConflictError",
    "RedactRulesConfig",
    "RedactionSession",
    "SessionCandidate",
    "append_review_entry",
    "build_audit_view_model",
    "build_cohort_comparison",
    "build_multi_audit_view_model",
    "build_multi_session_audit",
    "build_rsi_report",
    "build_sanitized_evidence_pack",
    "build_scoped_export_bundle",
    "build_session_audit",
    "classify_task_archetype",
    "compare_cohorts",
    "default_audit_filename",
    "diff_context_snapshots",
    "dry_run_scan",
    "dry_run_scoped_export",
    "evaluate_findings",
    "export_session_audit",
    "find_evidence_pack_leaks",
    "format_audit_text",
    "format_cohort_text",
    "format_multi_text",
    "format_rsi_markdown",
    "generate_eval_skeleton",
    "load_redact_rules_config",
    "load_review",
    "merge_intervals",
    "parse_since_days",
    "prepare_export_audit",
    "preview_export_selection",
    "profile_execution_spans",
    "project_session_stats_only",
    "redact_audit_payload",
    "redact_obj",
    "redact_text",
    "render_audit_html",
    "render_audit_markdown",
    "render_multi_html",
    "run_llm_review",
    "save_redact_rules_config",
    "validate_safe_regex",
]
