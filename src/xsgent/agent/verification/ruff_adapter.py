"""ruff 验证适配器：固定 JSON 输出，解析为结构化诊断（设计 0028 §6.3）。"""

from __future__ import annotations

import json
from typing import Any

from xsgent.agent.verification.models import (
    Diagnostic,
    VerificationReport,
    VerificationStatus,
)
from xsgent.agent.verification.protocol import (
    CompletedExecution,
    VerificationContext,
    VerifyArgs,
    make_report,
    tool_prefix,
)

MAX_DIAGNOSTIC_MESSAGE_CHARS = 500


def _resolve_targets(context: VerificationContext) -> list[str]:
    args = context.args
    root = context.root
    if args.scope == "all":
        return ["."]
    if args.scope == "module":
        targets: list[str] = []
        for name in args.modules:
            rel = context.module_paths.get(name)
            if rel and (root / rel).exists():
                targets.append(rel)
        return targets
    return [
        rel
        for rel in context.changed_files
        if rel.endswith(".py") and (root / rel).is_file()
    ]


class RuffAdapter:
    """``ruff check --output-format json``：诊断列表作为领域结果。"""

    name = "ruff"
    level = "L1"

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        del args
        targets = _resolve_targets(context)
        if not targets:
            return []
        return [*tool_prefix(context), "ruff", "check", "--output-format", "json", *targets]

    def parse(
        self,
        completed: CompletedExecution,
        context: VerificationContext,
    ) -> VerificationReport:
        output = completed.stdout.strip()
        diagnostics: list[Diagnostic] = []
        if output:
            try:
                payload: Any = json.loads(output)
            except json.JSONDecodeError as exc:
                return make_report(
                    self.name,
                    context,
                    completed,
                    status=VerificationStatus.PARSE_FAILED,
                    summary=f"ruff: JSON 解析失败（{exc}）",
                    next_actions=["查看原始输出证据，确认 ruff 输出未被污染"],
                )
            if isinstance(payload, list):
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    raw_loc = item.get("location")
                    loc: dict[str, Any] = raw_loc if isinstance(raw_loc, dict) else {}
                    row = loc.get("row")
                    col = loc.get("column")
                    fix = item.get("fix")
                    diagnostics.append(
                        Diagnostic(
                            file=str(item.get("filename") or ""),
                            line=row if isinstance(row, int) else None,
                            column=col if isinstance(col, int) else None,
                            severity="error",
                            rule=str(item.get("code") or ""),
                            message=str(item.get("message") or "")[:MAX_DIAGNOSTIC_MESSAGE_CHARS],
                            fix="ruff 提供自动修复建议" if fix else "",
                        )
                    )
        if diagnostics:
            status = VerificationStatus.FAILED
            summary = f"ruff: {len(diagnostics)} 处诊断"
            actions = ["修复 ruff 诊断后重跑 scripts/verify --level L1"]
        elif completed.exit_code in (0, None):
            status = VerificationStatus.PASSED
            summary = "ruff: clean"
            actions = []
        else:
            status = VerificationStatus.FAILED
            summary = f"ruff: 退出码 {completed.exit_code} 但没有可解析的诊断"
            actions = ["查看原始输出证据，确认 ruff 失败原因"]
        return make_report(
            self.name,
            context,
            completed,
            status=status,
            summary=summary,
            diagnostics=diagnostics,
            next_actions=actions,
        )
