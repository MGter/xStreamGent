"""分支验收的确定性事实采集与退回收敛评估（设计 0028 §7.2、§7.4）。

纯确定性代码，不调用 LLM；某一项无法读取时保留字段级 unknown/错误说明，
绝不静默删除字段或伪造失败详情。
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from xsgent.agent.verification.facts import load_module_map, validate_module_map
from xsgent.agent.worktrees import WorktreeStore

MAX_FACTS_CHARS = 4000
DEFAULT_DIFF_BLOAT_RATIO = 2.0

_DEBT_BLOCK_RE = re.compile(r"KNOWN_R\d_DEBT[^=]*=\s*frozenset\((.*?)\n\)", re.S)
_DEBT_ENTRY_RE = re.compile(r'\(\s*"([^"]+)",\s*"([^"]+)"(?:\s*,\s*"([^"]+)")?\s*\)')
_DESIGN_DOC_RE = re.compile(r"^docs/designs/(\d{4})-")
_DECISION_DOC_RE = re.compile(r"^docs/decisions/(\d{4})-")
_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.M)
_INIT_VERSION_RE = re.compile(r'__version__\s*=\s*"([^"]+)"')
_LAYERING_TEST = "tests/test_layering.py"
_VERSION_FILES = ("pyproject.toml", "src/xsgent/__init__.py")


def verification_revision(root: Path) -> str | None:
    """仅在完整可观测工作树上签发验证版本；限制/失败不能冒充相同版本。"""
    from xsgent.agent.branch.handoff import collect_worktree_state
    from xsgent.agent.git_state import GitStateError

    try:
        state = collect_worktree_state(root)
        if state.get("supported") and not state.get("limitations") and not state.get("missing"):
            head, dirty = state.get("head"), state.get("dirty_digest")
            if isinstance(head, str) and head and isinstance(dirty, str) and dirty:
                return f"{head}:{dirty}"
    except (OSError, RuntimeError, ValueError, GitStateError):
        pass
    return None


_SHELL_COMPOUND_OR_REDIRECT_MARKS = (
    ";",
    "&&",
    "||",
    "|",
    "\n",
    "\r",
    "&",
    ">",
    "<",
    "`",
    "$(",
    "…",
)
_NON_EXECUTING_TEST_FLAGS = frozenset(
    {
        "--version",
        "-V",
        "--help",
        "-h",
        "--collect-only",
        "--co",
        "--list-tests",
        "-N",
        "--show-only",
        "--print-labels",
        "--quiet",
        "-Q",
        "--dashboard",
        "-D",
        "-T",
        "-M",
        "-S",
        "-SP",
        "--script",
        "--build-and-test",
        "--help-full",
        "--help-command",
        "--help-manual",
        "--help-variable",
    }
)
_NON_TEST_COMMANDS = frozenset({"cmake", "echo", "true", "false", "printf", ":"})
_CTEST_ZERO_TESTS_RE = re.compile(
    r"(?:no\s+tests\s+were\s+found"
    r"|total\s+tests:\s*0\b"
    r"|0\s+tests?\s+passed,\s*0\s+tests?\s+failed"
    r"|\b0/0\s+test)",
    re.IGNORECASE,
)


def _split_single_command_tokens(command: str) -> list[str]:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    # 跳过前导环境变量赋值（如 CTEST_OUTPUT_ON_FAILURE=1）与 env 包装器
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "env":
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-"):
            name, _, _ = tok.partition("=")
            if name.isidentifier():
                idx += 1
                continue
        break
    return tokens[idx:]


def _test_executable(tokens: list[str]) -> str:
    """Resolve the command family without treating wrappers as proof of execution."""
    if not tokens:
        return ""
    exe = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return exe.removesuffix(".exe")


def is_independent_test_command(command: str) -> bool:
    """仅接受单条实际测试命令，排除帮助/版本/收集/仅构建/复合 shell 的假证明。"""
    from xsgent.status import classify_verify_level

    stripped = command.strip()
    if not stripped:
        return False
    if any(mark in stripped for mark in _SHELL_COMPOUND_OR_REDIRECT_MARKS):
        return False
    tokens = _split_single_command_tokens(stripped)
    if not tokens:
        return False
    exe = _test_executable(tokens)
    if exe in _NON_TEST_COMMANDS:
        return False
    for tok in tokens[1:]:
        if tok.split("=", 1)[0] in _NON_EXECUTING_TEST_FLAGS:
            return False
        if tok.startswith(
            ("--help-", "--show-only=", "--test-action", "--test-model", "--test-track")
        ):
            return False
    return classify_verify_level(stripped) in {"L3", "L4"}


def ctest_output_ran_tests(command: str, output: str) -> bool:
    """对 ctest 命令校验确实执行了测试，拒绝 'No tests were found' / 0 tests 假通过。"""
    tokens = _split_single_command_tokens(command.strip())
    if not tokens:
        return False
    exe = _test_executable(tokens)
    if exe != "ctest":
        return True
    # A missing summary is unknown, not a successful nonempty test run.
    if not output or _CTEST_ZERO_TESTS_RE.search(output):
        return False
    # CTest 4.5 omits the zero-failure clause on a successful run.
    # Keep the short form restricted to 100% and a nonzero test count.
    match = re.search(
        r"(?im)^\s*(?:\d+% tests passed,\s*\d+ tests failed"
        r"|100% tests passed) out of ([1-9]\d*)\s*$",
        output,
    )
    # CTest may exit 0 when all tests are skipped or disabled. Require at
    # least one actual Passed/Failed case alongside the nonzero summary.
    return match is not None and re.search(
        r"(?m)^\s*\d+\s*/\s*\d+ Test\s+#\s*\d+:.*?\.{2,}\s*"
        r"(?:Passed|\*\*\*Failed)\s+(?:[0-9.]+\s+sec)\s*$",
        output,
    ) is not None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _git_count(root: Path, rev_range: str) -> int | None:
    """用只读 git 查询提交数量；失败返回 None（字段级 unknown）。"""
    from xsgent.agent.git_state import Repo

    try:
        out = Repo(root).run("rev-list", "--count", rev_range, check=False, isolate=True).strip()
    except Exception:
        return None
    return int(out) if out.isdigit() else None


def _debt_entries(text: str | None) -> set[str]:
    if not text:
        return set()
    entries: set[str] = set()
    for block in _DEBT_BLOCK_RE.findall(text):
        for first, second, third in _DEBT_ENTRY_RE.findall(block):
            entries.add(f"{first}::{second}::{third}")
    return entries


def _number_conflicts(
    root: Path,
    changed: list[str],
    pattern: re.Pattern[str],
    subdir: str,
) -> list[str]:
    """改动新增/修改的设计或决策文档是否与他文撞号。"""
    changed_by_prefix: dict[str, list[str]] = {}
    for rel in changed:
        match = pattern.match(rel)
        if match:
            changed_by_prefix.setdefault(match.group(1), []).append(rel)
    conflicts: list[str] = []
    directory = root / subdir
    for prefix, rels in changed_by_prefix.items():
        if len(rels) > 1:
            conflicts.extend(rels)
            continue
        changed_name = Path(rels[0]).name
        if directory.is_dir():
            for other in directory.glob(f"{prefix}-*.md"):
                if other.name != changed_name:
                    conflicts.append(rels[0])
                    break
    return sorted(set(conflicts))


def _version_conflict(base: Path, changed: list[str]) -> bool | None:
    """改动涉及版本文件时，pyproject.toml 与 __init__.py 的版本号是否一致。"""
    if not any(rel in _VERSION_FILES for rel in changed):
        return False
    pyproject = _read_text(base / "pyproject.toml")
    init_py = _read_text(base / "src/xsgent/__init__.py")
    if pyproject is None or init_py is None:
        return None
    py_match = _VERSION_RE.search(pyproject)
    init_match = _INIT_VERSION_RE.search(init_py)
    if py_match is None or init_match is None:
        return None
    return py_match.group(1) != init_match.group(1)


def _shared_layer_hits(root: Path, changed: list[str]) -> list[str]:
    hits: list[str] = []
    for name, entry in sorted(load_module_map(root).items()):
        if not entry.shared_core:
            continue
        prefix = entry.path.rstrip("/") + "/"
        if any(rel == entry.path or rel.startswith(prefix) for rel in changed):
            hits.append(name)
    return hits


def collect_review_facts(
    *,
    root: Path,
    worktree_store: WorktreeStore | None = None,
    worktree_id: str | None = None,
    write_scopes: Sequence[str] = (),
) -> dict[str, Any]:
    """采集 verifier 专用的确定性事实：worktree 状态、diff 规模、跨文件约束。"""
    facts: dict[str, Any] = {
        "worktree_id": worktree_id,
        "state": None,
        "branch": None,
        "changed_files": [],
        "out_of_scope_files": [],
        "dirty_overlaps": [],
        "sibling_overlaps": {},
        "applicable": None,
        "conflicts": [],
        "lines_added": 0,
        "lines_deleted": 0,
        "diff_lines_total": 0,
        "diff_stat": "",
        "base_commit": None,
        "head_commit": None,
        "behind_main_commits": None,
        "write_scopes": list(write_scopes),
        "design_number_conflicts": [],
        "decision_number_conflicts": [],
        "debt_whitelist_added": [],
        "shared_layer_hits": [],
        "module_map_errors": [],
        "version_conflict": None,
        "errors": [],
    }
    repo_root = root
    content_root = root
    if worktree_store is not None and worktree_id:
        try:
            repo_root = worktree_store.repo_root
        except Exception:
            repo_root = root
        try:
            status = worktree_store.status(worktree_id)
            record = worktree_store.resolve(worktree_id)
            record_path = Path(record.path)
            content_root = record_path if record_path.is_dir() else repo_root
            added = int(status.get("lines_added") or 0)
            deleted = int(status.get("lines_deleted") or 0)
            facts.update(
                {
                    "state": status.get("state"),
                    "branch": status.get("branch"),
                    "changed_files": list(status.get("changed_files") or []),
                    "out_of_scope_files": list(status.get("out_of_scope_files") or []),
                    "dirty_overlaps": list(status.get("dirty_overlaps") or []),
                    "sibling_overlaps": dict(status.get("sibling_overlaps") or {}),
                    "applicable": status.get("applicable"),
                    "conflicts": list(status.get("conflicts") or []),
                    "lines_added": added,
                    "lines_deleted": deleted,
                    "diff_lines_total": added + deleted,
                    "diff_stat": str(status.get("diff_stat") or ""),
                    "base_commit": status.get("base_commit"),
                    "head_commit": status.get("head_commit"),
                    "write_scopes": list(status.get("write_scopes") or facts["write_scopes"]),
                }
            )
        except Exception as exc:
            facts["errors"].append(f"worktree 状态采集失败：{exc}")
    else:
        content_root = repo_root

    changed = [str(rel) for rel in facts["changed_files"]]
    base_commit = facts.get("base_commit")
    if isinstance(base_commit, str) and base_commit:
        facts["behind_main_commits"] = _git_count(repo_root, f"{base_commit}..HEAD")
    if any(rel == _LAYERING_TEST for rel in changed):
        old_entries = _debt_entries(_read_text(repo_root / _LAYERING_TEST))
        new_entries = _debt_entries(_read_text(content_root / _LAYERING_TEST))
        facts["debt_whitelist_added"] = sorted(new_entries - old_entries)
    facts["design_number_conflicts"] = _number_conflicts(
        repo_root, changed, _DESIGN_DOC_RE, "docs/designs"
    )
    facts["decision_number_conflicts"] = _number_conflicts(
        repo_root, changed, _DECISION_DOC_RE, "docs/decisions"
    )
    facts["shared_layer_hits"] = _shared_layer_hits(repo_root, changed)
    if (repo_root / "docs/harness/module-map.toml").is_file():
        facts["module_map_errors"] = validate_module_map(repo_root)
    facts["version_conflict"] = _version_conflict(content_root, changed)
    return facts


def _fmt_list(values: Any, *, empty: str = "（无）") -> str:
    if isinstance(values, dict):
        if not values:
            return empty
        return "; ".join(f"{k}=[{', '.join(map(str, v))}]" for k, v in values.items())
    if not values:
        return empty
    return ", ".join(str(v) for v in values)


def format_review_facts(facts: dict[str, Any], *, max_chars: int = MAX_FACTS_CHARS) -> str:
    """把确定性事实排成紧凑文本块，供 verifier prompt 消费（有字符上限）。"""
    changed = facts.get("changed_files") or []
    lines = [
        f"worktree: id={facts.get('worktree_id')} state={facts.get('state')} "
        f"branch={facts.get('branch')}",
        f"applicable: {facts.get('applicable')}；conflicts: {_fmt_list(facts.get('conflicts'))}",
        f"changed_files({len(changed)}): {_fmt_list(changed[:40])}",
        f"out_of_scope_files: {_fmt_list(facts.get('out_of_scope_files'))}",
        f"dirty_overlaps: {_fmt_list(facts.get('dirty_overlaps'))}",
        f"sibling_overlaps: {_fmt_list(facts.get('sibling_overlaps'))}",
        f"lines: +{facts.get('lines_added', 0)}/-{facts.get('lines_deleted', 0)} "
        f"total={facts.get('diff_lines_total', 0)}",
        f"diff_stat: {facts.get('diff_stat') or '（无改动）'}",
        f"base_commit={facts.get('base_commit')} head_commit={facts.get('head_commit')} "
        f"behind_main_commits={facts.get('behind_main_commits')}",
        f"write_scopes: {_fmt_list(facts.get('write_scopes'))}",
        f"shared_layer_hits: {_fmt_list(facts.get('shared_layer_hits'))}",
        f"version_conflict: {facts.get('version_conflict')}",
        f"design_number_conflicts: {_fmt_list(facts.get('design_number_conflicts'))}",
        f"decision_number_conflicts: {_fmt_list(facts.get('decision_number_conflicts'))}",
        f"debt_whitelist_added: {_fmt_list(facts.get('debt_whitelist_added'))}",
        f"module_map_errors: {_fmt_list(facts.get('module_map_errors'))}",
        f"facts_errors: {_fmt_list(facts.get('errors'))}",
    ]
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


def evaluate_review_convergence(
    history: Sequence[dict[str, Any]],
    *,
    diff_bloat_ratio: float = DEFAULT_DIFF_BLOAT_RATIO,
) -> dict[str, Any]:
    """评估最近两轮退回是否出现重复原因或 diff 膨胀（确定性，不调用 LLM）。"""
    rejected: list[dict[str, Any]] = [
        dict(item)
        for item in history
        if isinstance(item, dict) and not item.get("approve") and not item.get("invalid")
    ]
    same_reason = False
    diff_bloat = False
    prev_diff: int | None = None
    curr_diff: int | None = None
    reason_class: str | None = None
    if len(rejected) >= 2:
        last, prev = rejected[-1], rejected[-2]
        last_reason = last.get("reason_class")
        prev_reason = prev.get("reason_class")
        reason_class = str(last_reason) if isinstance(last_reason, str) else None
        if isinstance(last_reason, str) and last_reason and last_reason == prev_reason:
            same_reason = True
        raw_prev = prev.get("diff_lines_total")
        raw_curr = last.get("diff_lines_total")
        if isinstance(raw_prev, int) and isinstance(raw_curr, int):
            prev_diff, curr_diff = raw_prev, raw_curr
            if raw_prev > 0 and raw_curr > raw_prev * diff_bloat_ratio:
                diff_bloat = True
    elif len(rejected) == 1:
        only_reason = rejected[-1].get("reason_class")
        reason_class = str(only_reason) if isinstance(only_reason, str) else None
    triggers: list[str] = []
    if same_reason:
        triggers.append("same_reason_repeat")
    if diff_bloat:
        triggers.append("diff_bloat")
    trigger = "both" if len(triggers) == 2 else (triggers[0] if triggers else None)
    return {
        "trigger": trigger,
        "reason_class": reason_class,
        "prev_diff_lines": prev_diff,
        "curr_diff_lines": curr_diff,
        "suggest_clean_restart": bool(trigger),
        "rejected_rounds": len(rejected),
    }


def format_convergence_hint(convergence: dict[str, Any]) -> str:
    """把收敛评估转成注入续修代理的短指令；无触发时返回空串。"""
    trigger = convergence.get("trigger")
    if not trigger:
        return ""
    parts = ["[收敛提示] 连续退回已经出现收敛风险，请先对齐根因再改动："]
    if trigger in ("same_reason_repeat", "both"):
        parts.append(
            f"最近两轮因同一原因（{convergence.get('reason_class') or 'unknown'}）被退回；"
            "请回到失败条目本身做最小修正，不要在未定位根因时扩大改动。"
        )
    if trigger in ("diff_bloat", "both"):
        parts.append(
            f"diff 行数从 {convergence.get('prev_diff_lines')} 增长到 "
            f"{convergence.get('curr_diff_lines')}，明显膨胀；请停止继续堆改动，"
            "优先收敛范围或评估重开干净分支。"
        )
    if convergence.get("suggest_clean_restart"):
        parts.append("若下一轮仍无法收敛，应向 Trunk 建议用原验收条目重开干净分支。")
    return "\n".join(parts)


_TRIVIAL_REVIEW_EVIDENCE = frozenset(
    {
        "ok",
        "okay",
        "pass",
        "passed",
        "yes",
        "lgtm",
        "done",
        "good",
        "fine",
        "通过",
        "可以",
        "没问题",
        "已验证",
    }
)


def validate_review_submission(
    *,
    approve: bool,
    feedback: str,
    reason_class: str | None,
    items: Sequence[Any] | None,
    acceptance_items: Sequence[Any],
    require_review_items: bool,
    valid_reason_classes: Sequence[str] | frozenset[str] | set[str],
) -> tuple[Any, ...]:
    """纯函数校验 `branch_review` 结构化验收输入（0035 PR5）。"""
    from xsgent.agent.branch.models import SIGNAL_INVALID, BranchControlError

    if not approve and not feedback.strip():
        raise BranchControlError(
            SIGNAL_INVALID,
            "approve=false 时必须提供具体 feedback 修改意见",
            next_action="补齐可执行修改意见后重新调用 branch_review",
        )
    if reason_class is not None and (
        not isinstance(reason_class, str) or reason_class not in valid_reason_classes
    ):
        raise BranchControlError(
            SIGNAL_INVALID,
            f"reason_class 不合法：{reason_class!r}",
            next_action=(
                "从 intent_mismatch / missing_item / scope_creep / integration_conflict / "
                "over_engineering / test_gap 中选择，或省略"
            ),
        )
    item_verdicts = tuple(items or ())
    target_items = tuple(acceptance_items or ())
    target_item_ids = [item.id for item in target_items]
    if item_verdicts and not target_items:
        raise BranchControlError(
            SIGNAL_INVALID,
            "目标分支未定义 acceptance_items，不能提交逐条举证 items",
            next_action="改为提交 approve/feedback/reason_class，或先补充 acceptance_items",
        )
    if item_verdicts:
        given_ids = [item.id for item in item_verdicts]
        if len(set(given_ids)) != len(given_ids):
            raise BranchControlError(
                SIGNAL_INVALID,
                "items 中存在重复条目 id",
                next_action="每条 acceptance item 只提交一个结论",
            )
        unknown_ids = [item_id for item_id in given_ids if item_id not in target_item_ids]
        if unknown_ids:
            raise BranchControlError(
                SIGNAL_INVALID,
                f"items 含未知条目 id：{', '.join(unknown_ids)}",
                next_action=f"只能使用验收条目 id：{', '.join(target_item_ids)}",
            )
        missing_ids = [item_id for item_id in target_item_ids if item_id not in given_ids]
        if missing_ids:
            raise BranchControlError(
                SIGNAL_INVALID,
                f"items 遗漏验收条目 id：{', '.join(missing_ids)}",
                next_action="逐条覆盖全部 acceptance_items（non_goal 也需要结论）",
            )
        if approve:
            bad = [
                f"{item.id}={item.verdict}" for item in item_verdicts if item.verdict != "pass"
            ]
            if bad:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    f"存在未通过条目（{', '.join(bad)}），不得提交 approve=true",
                    next_action="改为 approve=false 并给出 feedback，或修正后重新验收",
                )
            weak_evidence = [
                item.id
                for item in item_verdicts
                if not item.evidence.strip()
                or item.evidence.strip().lower().rstrip(".!。！") in _TRIVIAL_REVIEW_EVIDENCE
            ]
            if weak_evidence:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    (
                        f"验收条目缺少具体证据（{', '.join(weak_evidence)}），"
                        "不能以空白或空泛词提交 approve=true"
                    ),
                    next_action=(
                        "为每条验收项提供具体检查依据"
                        "（如测试名、命令结果、文件/diff 位置或报告引用）"
                    ),
                )
    elif approve and target_items and require_review_items:
        raise BranchControlError(
            SIGNAL_INVALID,
            f"该分支定义了验收条目但未提交 items（缺失：{', '.join(target_item_ids)}）",
            next_action="调用 branch_review 时逐条提供 items=[{id, verdict, evidence}, ...]",
        )
    return item_verdicts
