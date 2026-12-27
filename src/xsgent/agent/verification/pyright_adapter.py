"""pyright 验证适配器：优先 JSON 输出，解析类型诊断（设计 0028 §6.3）。"""

from __future__ import annotations

import json
from pathlib import Path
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


def _relative(file: str, root: Path) -> str:
    try:
        return str(Path(file).resolve().relative_to(root.resolve()))
    except (OSError, ValueError):
        return file


def _resolve_targets(context: VerificationContext) -> list[str]:
    args = context.args
    root = context.root
    if args.scope == "all":
        return []
    if args.scope == "module":
        targets: list[str] = []
        for name in args.modules:
            rel = context.module_paths.get(name)
            if rel and (root / rel).exists():
                targets.append(rel)
        return targets
    if any(rel in ("pyproject.toml", "pyrightconfig.json") for rel in context.changed_files):
        return []
    return [
        rel
        for rel in context.changed_files
        if rel.endswith(".py") and (root / rel).is_file()
    ]


class PyrightAdapter:
    """``pyright --outputjson``：错误/警告作为结构化诊断。"""

    name = "pyright"
    level = "L2"

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        del args
        if context.args.scope == "changed":
            config_changed = any(
                rel in ("pyproject.toml", "pyrightconfig.json")
                for rel in context.changed_files
            )
            targets = _resolve_targets(context)
            if not targets and not config_changed:
                return []
        else:
            targets = _resolve_targets(context)
            if context.args.scope == "module" and not targets:
                return []
        return [*tool_prefix(context), "pyright", "--outputjson", *targets]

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
                    summary=f"pyright: JSON 解析失败（{exc}）",
                    next_actions=["查看原始输出证据，确认 pyright 输出未被污染"],
                )
            raw_diags = payload.get("generalDiagnostics") if isinstance(payload, dict) else None
            if isinstance(raw_diags, list):
                for item in raw_diags:
                    if not isinstance(item, dict):
                        continue
                    raw_range = item.get("range")
                    rng: dict[str, Any] = raw_range if isinstance(raw_range, dict) else {}
                    raw_start = rng.get("start")
                    start: dict[str, Any] = raw_start if isinstance(raw_start, dict) else {}
                    line = start.get("line")
                    char = start.get("character")
                    diagnostics.append(
                        Diagnostic(
                            file=_relative(str(item.get("file") or ""), context.root),
                            line=line + 1 if isinstance(line, int) else None,
                            column=char + 1 if isinstance(char, int) else None,
                            severity=str(item.get("severity") or "error").lower(),
                            rule=str(item.get("rule") or ""),
                            message=str(item.get("message") or "")[:MAX_DIAGNOSTIC_MESSAGE_CHARS],
                        )
                    )
        errors = [d for d in diagnostics if d.severity == "error"]
        warnings = [d for d in diagnostics if d.severity != "error"]
        if errors:
            status = VerificationStatus.FAILED
            summary = f"pyright: {len(errors)} errors, {len(warnings)} warnings"
            actions = ["修复 pyright 类型错误后重跑 scripts/verify --level L2"]
        elif completed.exit_code in (0, None):
            status = VerificationStatus.PASSED
            summary = f"pyright: 0 errors, {len(warnings)} warnings"
            actions = []
        else:
            status = VerificationStatus.FAILED
            summary = f"pyright: 退出码 {completed.exit_code} 但没有可解析的错误诊断"
            actions = ["查看原始输出证据，确认 pyright 失败原因"]
        return make_report(
            self.name,
            context,
            completed,
            status=status,
            summary=summary,
            diagnostics=diagnostics,
            next_actions=actions,
        )
