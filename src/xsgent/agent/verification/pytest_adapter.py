"""pytest 验证适配器：优先 JUnit XML，失败时保留原始输出（设计 0028 §6.3、设计 0031）。"""

from __future__ import annotations

import importlib.util
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from xsgent.agent.verification.impact import ImpactPlan, resolve_impact_plan
from xsgent.agent.verification.models import (
    Failure,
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

JUNIT_FILENAME = "pytest-junit.xml"
MAX_FAILURE_MESSAGE_CHARS = 400
MAX_FAILURES = 100
XDIST_MIN_TARGETS = 4


def _artifact_dir(context: VerificationContext) -> Path:
    if context.artifact_dir is not None:
        context.artifact_dir.mkdir(parents=True, exist_ok=True)
        return context.artifact_dir
    fallback = Path(tempfile.gettempdir()) / "xsgent-verify-artifacts"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _xdist_available() -> bool:
    """检测当前环境是否安装 pytest-xdist。"""
    return importlib.util.find_spec("xdist") is not None


def _should_use_xdist(args: VerifyArgs, plan: ImpactPlan) -> bool:
    if args.serial or not _xdist_available():
        return False
    return plan.mode == "full" or len(plan.targets) >= XDIST_MIN_TARGETS


def _format_mode_tag(args: VerifyArgs, plan: ImpactPlan, *, use_xdist: bool) -> str:
    parts: list[str] = []
    if plan.mode == "targeted":
        if plan.total_test_files > 0:
            parts.append(f"targeted: {len(plan.targets)}/{plan.total_test_files} files")
        else:
            parts.append(f"targeted: {len(plan.targets)} targets")
    else:
        if plan.fallback_reason:
            parts.append(f"full: fallback={plan.fallback_reason}")
        else:
            parts.append("full")
    if use_xdist:
        parts.append("xdist=worksteal")
    if args.marker_expr:
        parts.append(f"m={args.marker_expr}")
    return f" [{', '.join(parts)}]" if parts else ""


class PytestAdapter:
    """``pytest -q --junitxml=...``：支持 AST 选测、xdist 并行与 JUnit XML 结构化解析。"""

    name = "pytest"
    level = "L3"

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        plan = resolve_impact_plan(context)
        if not plan.targets:
            return []
        xml_path = _artifact_dir(context) / JUNIT_FILENAME
        argv = [
            *tool_prefix(context),
            "pytest",
            "-q",
            f"--junitxml={xml_path}",
        ]
        if _should_use_xdist(args, plan):
            argv.extend(["-n", "auto", "--dist", "worksteal"])
        if args.marker_expr:
            argv.extend(["-m", args.marker_expr])
        argv.extend(plan.targets)
        return argv

    def parse(
        self,
        completed: CompletedExecution,
        context: VerificationContext,
    ) -> VerificationReport:
        xml_path = _artifact_dir(context) / JUNIT_FILENAME
        plan = resolve_impact_plan(context)
        use_xdist = "-n" in completed.argv
        mode_tag = _format_mode_tag(context.args, plan, use_xdist=use_xdist)

        if not xml_path.is_file():
            output = completed.combined_output()
            if completed.exit_code == 5 or "no tests ran" in output.lower():
                return make_report(
                    self.name,
                    context,
                    completed,
                    status=VerificationStatus.SKIPPED,
                    summary=f"pytest{mode_tag}: 未收集到测试",
                )
            if completed.exit_code in (0, None):
                return make_report(
                    self.name,
                    context,
                    completed,
                    status=VerificationStatus.PARSE_FAILED,
                    summary=f"pytest{mode_tag}: 未生成 JUnit XML，无法确认测试结果",
                    next_actions=["查看原始输出证据，确认 pytest 是否被插件或参数影响"],
                )
            return make_report(
                self.name,
                context,
                completed,
                status=VerificationStatus.PARSE_FAILED,
                summary=f"pytest{mode_tag}: 退出码 {completed.exit_code} 且没有 JUnit XML",
                next_actions=["查看原始输出证据，确认 pytest 失败原因"],
            )
        try:
            tree = ET.parse(xml_path)
        except (ET.ParseError, OSError) as exc:
            return make_report(
                self.name,
                context,
                completed,
                status=VerificationStatus.PARSE_FAILED,
                summary=f"pytest{mode_tag}: JUnit XML 解析失败（{exc}）",
                next_actions=["查看原始输出证据"],
            )
        root = tree.getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        total = 0
        failed = 0
        errored = 0
        skipped = 0
        failures: list[Failure] = []
        for suite in suites:
            total += int(suite.attrib.get("tests") or 0)
            failed += int(suite.attrib.get("failures") or 0)
            errored += int(suite.attrib.get("errors") or 0)
            skipped += int(suite.attrib.get("skipped") or 0)
            for case in suite.iter("testcase"):
                classname = str(case.attrib.get("classname") or "")
                name = str(case.attrib.get("name") or "")
                case_id = f"{classname}::{name}" if classname else name
                file_hint = classname.replace(".", "/") + ".py" if classname else ""
                failure_node = case.find("failure")
                error_node = case.find("error")
                node = failure_node if failure_node is not None else error_node
                if node is None:
                    continue
                message = str(node.attrib.get("message") or "")
                text = (node.text or "").strip()
                detail = (message + "\n" + text).strip()[:MAX_FAILURE_MESSAGE_CHARS]
                failures.append(
                    Failure(
                        case=case_id,
                        message=detail,
                        kind="test" if failure_node is not None else "error",
                        file=file_hint,
                        outcome="failed" if failure_node is not None else "error",
                    )
                )
                if len(failures) >= MAX_FAILURES:
                    break
        if failed == 0 and errored == 0 and len(failures) > 0:
            # 计数属性缺失但 XML 里存在失败节点：以节点为准
            failed = sum(1 for f in failures if f.outcome == "failed")
            errored = sum(1 for f in failures if f.outcome == "error")
        if total == 0 and not failures:
            status = VerificationStatus.SKIPPED
            summary = f"pytest{mode_tag}: 未收集到测试"
            actions: list[str] = []
        elif failed or errored or failures:
            status = VerificationStatus.FAILED
            summary = (
                f"pytest{mode_tag}: {total} tests, {failed} failed, "
                f"{errored} errors, {skipped} skipped"
            )
            actions = ["按 failures 中的用例修复后重跑 scripts/verify --level L3"]
        elif completed.exit_code in (0, None):
            status = VerificationStatus.PASSED
            summary = f"pytest{mode_tag}: {total} tests passed, {skipped} skipped"
            actions = []
        else:
            status = VerificationStatus.FAILED
            summary = f"pytest{mode_tag}: 退出码 {completed.exit_code}，XML 未记录失败用例"
            actions = ["查看原始输出证据，确认 pytest 失败原因"]
        return make_report(
            self.name,
            context,
            completed,
            status=status,
            summary=summary,
            failures=failures[:MAX_FAILURES],
            next_actions=actions,
        )
