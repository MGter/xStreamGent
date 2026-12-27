"""验证应用服务（L3）：CLI、TUI、Web 与 ``scripts/verify`` 共用的唯一验证入口。

设计 0028 §6：人通过 ``scripts/verify`` 调用，Agent 经同一服务执行；
CLI、TUI、Web 不各自拼接验证命令或解析工具输出。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from xsgent.agent.verification import (
    VerificationAdapter,
    VerificationContext,
    VerificationReport,
    VerificationRequestError,
    VerifyArgs,
    adapters_for_level,
    collect_verification_facts,
    load_module_map,
    run_adapters,
)
from xsgent.agent.verification.runner import Executor


@dataclass(frozen=True)
class VerificationRun:
    """一次项目级验证调用的结果（报告列表 + 聚合事实）。"""

    root: str
    args: dict[str, Any]
    reports: tuple[VerificationReport, ...]
    facts: dict[str, Any]

    @property
    def ok(self) -> bool:
        return bool(self.facts.get("ok"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "args": dict(self.args),
            "facts": dict(self.facts),
            "reports": [r.to_dict() for r in self.reports],
        }


def _git(root: Path, *args: str) -> str | None:
    """运行只读 git 查询；git 缺失、非仓库或失败时返回 None。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def collect_changed_files(root: Path, *, base_ref: str | None = None) -> tuple[str, ...]:
    """收集相对仓库根的改动文件（已跟踪相对 base_ref/HEAD 的差异 + 未跟踪文件）。"""
    changed: list[str] = []
    ref = (base_ref or "").strip() or "HEAD"
    diff_out = _git(root, "diff", "--name-only", ref)
    for line in (diff_out or "").splitlines():
        rel = line.strip()
        if rel and rel not in changed:
            changed.append(rel)
    untracked = _git(root, "ls-files", "--others", "--exclude-standard")
    for line in (untracked or "").splitlines():
        rel = line.strip()
        if rel and rel not in changed:
            changed.append(rel)
    return tuple(sorted(changed))


def collect_git_state(root: Path) -> tuple[str | None, bool | None]:
    """返回 (HEAD 提交, 工作区是否有改动)；非 git 仓库返回 (None, None)。"""
    head = (_git(root, "rev-parse", "--verify", "-q", "HEAD") or "").strip() or None
    status = _git(root, "status", "--porcelain")
    if status is None:
        return head, None
    return head, bool(status.strip())


def build_verification_context(
    root: Path,
    args: VerifyArgs,
    *,
    task_id: str | None = None,
    artifact_dir: Path | None = None,
) -> VerificationContext:
    """构造验证上下文：解析功能地图、改动文件与 Git 环境。"""
    module_map = load_module_map(root)
    module_paths = {name: entry.path for name, entry in module_map.items()}
    module_guards = {name: entry.guards for name, entry in module_map.items()}
    shared_core_modules = frozenset(
        name for name, entry in module_map.items() if entry.shared_core
    )
    if args.scope == "module":
        if not args.modules:
            raise VerificationRequestError(
                "missing_module", "scope=module 时必须提供至少一个 --module 名称"
            )
        unknown = [name for name in args.modules if name not in module_paths]
        if unknown:
            available = ", ".join(sorted(module_paths)) or "无"
            raise VerificationRequestError(
                "unknown_module",
                f"功能地图中没有这些模块：{', '.join(unknown)}（可用：{available}）",
            )
    changed = (
        collect_changed_files(root, base_ref=args.base_ref) if args.scope == "changed" else ()
    )
    git_head, dirty = collect_git_state(root)
    return VerificationContext(
        root=root,
        args=args,
        changed_files=changed,
        module_paths=module_paths,
        module_guards=module_guards,
        shared_core_modules=shared_core_modules,
        artifact_dir=artifact_dir,
        task_id=task_id,
        workspace_root=root,
        git_head=git_head,
        dirty=dirty,
    )


def run_project_verification(
    root: Path,
    args: VerifyArgs | None = None,
    *,
    task_id: str | None = None,
    executor: Executor | None = None,
    evidence_dir: Path | None = None,
    adapters: Sequence[VerificationAdapter] | None = None,
) -> VerificationRun:
    """运行项目级验证并返回报告集合。"""
    args = args or VerifyArgs()
    if args.background:
        raise VerificationRequestError(
            "background_unsupported",
            "脚本入口不支持后台执行；请在 Agent 会话中通过后台任务调用验证服务",
        )
    root = root.resolve()
    selected = list(adapters) if adapters is not None else adapters_for_level(args.level)
    with tempfile.TemporaryDirectory(prefix="xsgent-verify-") as tmp:
        context = build_verification_context(
            root,
            args,
            task_id=task_id,
            artifact_dir=Path(tmp) / "artifacts",
        )
        reports = run_adapters(selected, context, executor=executor, evidence_dir=evidence_dir)
    facts = collect_verification_facts(reports)
    return VerificationRun(
        root=str(root),
        args=args.model_dump(),
        reports=tuple(reports),
        facts=facts,
    )


def format_verification_run(run: VerificationRun) -> str:
    """把验证结果渲染为简洁的中文文本摘要。"""
    lines = [
        f"[verify] level={run.args.get('level')} scope={run.args.get('scope')} "
        f"overall={run.facts.get('overall')} reports={len(run.reports)}"
    ]
    for report in run.reports:
        exit_code = report.execution.exit_code
        evidence = report.execution.evidence_ref or "无"
        lines.append(
            f"- {report.tool:<7} {report.status.value:<12} {report.summary} "
            f"(exit={exit_code}, {report.execution.duration_ms}ms, evidence={evidence})"
        )
        for failure in report.failures[:5]:
            first_line = failure.message.splitlines()[0] if failure.message else ""
            lines.append(f"    ! {failure.case}: {first_line[:160]}")
        for diag in report.diagnostics[:5]:
            loc = f"{diag.file}:{diag.line or 0}:{diag.column or 0}"
            lines.append(f"    ! {loc} {diag.rule} {diag.message[:160]}")
        for action in report.next_actions:
            lines.append(f"    → {action}")
    return "\n".join(lines)


def record_verification_run(session: Any, run: VerificationRun) -> list[dict[str, Any]]:
    """把验证报告摘要写入会话审计（``harness/verification_report``），不塞入完整原文。

    完整原始输出已通过 ``raw_evidence_refs`` 留底，审计只存紧凑摘要。
    """
    written: list[dict[str, Any]] = []
    from xsgent.agent.branch.handoff import collect_worktree_state

    root = Path(run.root)
    state = collect_worktree_state(root)
    workspace_version = (
        f"{state.get('head') or ''}:{state.get('dirty_digest') or ''}"
        if state.get("supported")
        else ""
    )
    scope = str(run.args.get("scope") or "")
    changed = list(collect_changed_files(root)) if scope == "changed" else []
    for report in run.reports:
        compact = report.to_compact_dict()
        compact["scope"] = scope
        compact["changed_files"] = changed
        compact["workspace_version"] = workspace_version
        session.record_telemetry("harness/verification_report", compact)
        written.append(compact)
    return written


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify",
        description="可信 Harness 统一验证入口（设计 0028）：ruff / pyright / pytest。",
    )
    parser.add_argument("--level", default="L1", choices=["L1", "L2", "L3"], help="验证层级")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="只验证改动文件（默认）")
    scope.add_argument("--all", action="store_true", help="验证整个项目")
    parser.add_argument(
        "--module",
        action="append",
        default=[],
        metavar="NAME",
        help="按功能地图模块名验证（可重复）；与 --changed/--all 互斥",
    )
    parser.add_argument(
        "--base",
        default=None,
        dest="base_ref",
        help="scope=changed 时的 Git 对比基线（默认 HEAD，如 origin/main）",
    )
    parser.add_argument(
        "--serial",
        action="store_true",
        help="禁用 pytest-xdist 多核并行与 L1/L2/L3 适配器并发",
    )
    parser.add_argument(
        "--marker",
        default=None,
        dest="marker_expr",
        help="传递给 pytest -m 的 marker 过滤表达式（如 'not slow'）",
    )
    parser.add_argument("--timeout-seconds", type=int, default=None, help="单条命令超时秒数")
    parser.add_argument("--output-budget", type=int, default=12000, help="摘要输出预算字符数")
    parser.add_argument("--root", default=None, help="项目根目录（默认当前目录）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument(
        "--background",
        action="store_true",
        help="请求后台执行（脚本入口会明确报错，仅 Agent 会话支持）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    ns = parser.parse_args(argv)
    if ns.module and (ns.all or ns.changed):
        parser.error("--module 与 --changed/--all 互斥")
    if ns.all:
        scope_value = "all"
    elif ns.module:
        scope_value = "module"
    else:
        scope_value = "changed"
    try:
        args = VerifyArgs(
            level=ns.level,
            scope=scope_value,
            modules=tuple(ns.module or ()),
            timeout_seconds=ns.timeout_seconds,
            output_budget=ns.output_budget,
            background=ns.background,
            base_ref=ns.base_ref,
            serial=ns.serial,
            marker_expr=ns.marker_expr,
        )
        run = run_project_verification(
            Path(ns.root).expanduser() if ns.root else Path.cwd(),
            args,
        )
    except VerificationRequestError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except ValidationError as exc:
        print(f"错误：验证参数不合法：{exc}", file=sys.stderr)
        return 2
    if ns.json:
        print(json.dumps(run.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_verification_run(run))
    return 0 if run.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
