"""xsgent 评测运行器：固定任务 + 检查脚本，统计通过率、token、轮数、工具调用数与耗时。

用法（在仓库根目录）::

    uv run python evals/run.py              # 跑全部任务，结果写到 evals/results/<时间戳>.json
    uv run python evals/run.py --filter py- --repeat 3 --model gpt-4.1
    uv run python evals/run.py --dry-run    # 不调用模型：检查脚本须对参考解通过、对初始文件失败
    uv run python evals/run.py --compare old.json new.json   # 改动前后对比

每个任务是 ``evals/tasks/<id>/``：

- ``task.toml``：``prompt``、``timeout``（秒）、``check``（检查命令）、可选 ``title``、``requires``
  （需要的可执行文件，如 cmake；缺少时跳过该任务）；
- ``files/``：初始工作区，复制到临时目录后 ``git init`` + 提交，再在里面运行 ``xsgent run``；
- ``solution/``：参考解，覆盖到 ``files/`` 之上即为正确结果；``solution/ANSWER.txt`` 是参考回答
  （只问答、不改文件的任务用）；
- 检查脚本（通常是 ``check.py``）放在任务目录里、不复制进工作区，模型看不到。

检查命令里的 ``{python}`` 替换为当前解释器、``{task_dir}`` 替换为任务目录；它在工作区里运行，
环境变量 ``EVAL_ANSWER_FILE`` 指向保存了模型最终回答的文件、``EVAL_TASK_DIR`` 指向任务目录。
退出码 0 表示通过。
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
TASKS_DIR = EVALS_DIR / "tasks"
RESULTS_DIR = EVALS_DIR / "results"
ANSWER_NAME = "ANSWER.txt"
DEFAULT_PERMISSION = "workspace-write"  # xsgent run --permission 的预设名
CHECK_TIMEOUT = 300
MAX_CHECK_OUTPUT = 2000


class TaskError(Exception):
    """任务文件不合法。"""


@dataclass
class Task:
    id: str
    dir: Path
    prompt: str
    check: str
    timeout: int = 600
    title: str = ""
    requires: list[str] = field(default_factory=list)

    @property
    def files_dir(self) -> Path:
        return self.dir / "files"

    @property
    def solution_dir(self) -> Path:
        return self.dir / "solution"

    def missing_requirements(self) -> list[str]:
        return [name for name in self.requires if shutil.which(name) is None]


def load_task(task_dir: Path) -> Task:
    """读取并校验一个任务目录。"""
    toml_path = task_dir / "task.toml"
    if not toml_path.is_file():
        raise TaskError(f"{task_dir.name}：缺少 task.toml")
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise TaskError(f"{task_dir.name}：task.toml 解析失败：{exc}") from exc
    known = {"prompt", "check", "timeout", "title", "requires"}
    unknown = set(data) - known
    if unknown:
        raise TaskError(f"{task_dir.name}：未知字段 {sorted(unknown)}")
    prompt = data.get("prompt")
    check = data.get("check")
    timeout = data.get("timeout", 600)
    requires = data.get("requires", [])
    if not isinstance(prompt, str) or not prompt.strip():
        raise TaskError(f"{task_dir.name}：prompt 必须是非空字符串")
    if not isinstance(check, str) or not check.strip():
        raise TaskError(f"{task_dir.name}：check 必须是非空字符串")
    if not isinstance(timeout, int) or timeout <= 0:
        raise TaskError(f"{task_dir.name}：timeout 必须是正整数（秒）")
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
        raise TaskError(f"{task_dir.name}：requires 必须是字符串列表")
    task = Task(
        id=task_dir.name,
        dir=task_dir,
        prompt=prompt.strip(),
        check=check.strip(),
        timeout=timeout,
        title=str(data.get("title", "")),
        requires=list(requires),
    )
    if not task.files_dir.is_dir():
        raise TaskError(f"{task.id}：缺少 files/ 目录")
    if not task.solution_dir.is_dir():
        raise TaskError(f"{task.id}：缺少 solution/ 目录（参考解）")
    return task


def discover_tasks(pattern: str | None = None) -> list[Task]:
    """列出全部任务（按 id 排序）；pattern 是 id 子串，逗号分隔表示多个。"""
    wanted = [p.strip() for p in pattern.split(",")] if pattern else []
    tasks: list[Task] = []
    for task_dir in sorted(p for p in TASKS_DIR.iterdir() if p.is_dir()):
        if task_dir.name.startswith((".", "_")):
            continue
        if wanted and not any(w in task_dir.name for w in wanted):
            continue
        tasks.append(load_task(task_dir))
    return tasks


# ---------------- 工作区与检查 ----------------


def prepare_workspace(task: Task, dest: Path, *, solution: bool = False, git: bool = True) -> None:
    """把 files/ 复制到 dest；solution=True 时再把参考解覆盖上去（ANSWER.txt 除外）。"""
    shutil.copytree(task.files_dir, dest, dirs_exist_ok=True)
    if solution:
        shutil.copytree(
            task.solution_dir,
            dest,
            dirs_exist_ok=True,
            ignore=lambda _dir, names: [n for n in names if n == ANSWER_NAME],
        )
    if git and shutil.which("git") is not None:
        quiet: dict[str, Any] = {"cwd": dest, "capture_output": True, "check": False}
        identity = ["-c", "user.name=xsgent-eval", "-c", "user.email=eval@localhost"]
        subprocess.run(["git", "init", "-q"], **quiet)
        subprocess.run(["git", "add", "-A"], **quiet)
        subprocess.run(["git", *identity, "commit", "-q", "-m", "initial"], **quiet)


def reference_answer(task: Task) -> str:
    path = task.solution_dir / ANSWER_NAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


@dataclass
class CheckResult:
    passed: bool
    output: str


def run_check(task: Task, workspace: Path, answer: str) -> CheckResult:
    """在工作区里运行检查命令；回答通过 EVAL_ANSWER_FILE 传给它。"""
    command = task.check.replace("{python}", shlex.quote(sys.executable)).replace(
        "{task_dir}", shlex.quote(str(task.dir))
    )
    with tempfile.TemporaryDirectory(prefix="xsgent-eval-answer-") as scratch:
        answer_file = Path(scratch) / "answer.txt"
        answer_file.write_text(answer, encoding="utf-8")
        env = {
            **os.environ,
            "EVAL_ANSWER_FILE": str(answer_file),
            "EVAL_TASK_DIR": str(task.dir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            proc = subprocess.run(
                shlex.split(command),
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=CHECK_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(False, f"检查超时（{CHECK_TIMEOUT}s）")
        except OSError as exc:
            return CheckResult(False, f"无法运行检查命令：{exc}")
    output = (proc.stdout + proc.stderr).strip()
    return CheckResult(proc.returncode == 0, output[-MAX_CHECK_OUTPUT:])


@dataclass
class DryRunResult:
    task: str
    ok: bool
    skipped: str = ""
    problems: list[str] = field(default_factory=list)


def dry_run_task(task: Task) -> DryRunResult:
    """不调用模型：检查脚本必须对原始文件失败、对参考解通过。"""
    missing = task.missing_requirements()
    if missing:
        return DryRunResult(task.id, ok=True, skipped=f"缺少 {', '.join(missing)}")
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix=f"xsgent-eval-{task.id}-") as tmp:
        base = Path(tmp)
        original = base / "original"
        prepare_workspace(task, original, git=False)
        before = run_check(task, original, "")
        if before.passed:
            problems.append("检查脚本对未修改的初始文件也通过了")
        solved = base / "solved"
        prepare_workspace(task, solved, solution=True, git=False)
        after = run_check(task, solved, reference_answer(task))
        if not after.passed:
            problems.append(f"检查脚本对参考解失败：{after.output}")
    return DryRunResult(task.id, ok=not problems, problems=problems)


# ---------------- 真实运行 ----------------


def xsgent_command() -> list[str]:
    """默认用当前解释器运行 xsgent（与仓库同一个虚拟环境）。"""
    override = os.environ.get("XSGENT_EVAL_CMD")
    return shlex.split(override) if override else [sys.executable, "-m", "xsgent"]


def session_stats(session_id: str | None) -> dict[str, Any]:
    """从会话文件统计模型调用轮数、工具调用次数与审计遥测指标（读不到时为 None）。"""
    stats: dict[str, Any] = {
        "turns": None,
        "tool_calls": None,
        "active_s": None,
        "cache_hit_rate": None,
        "prefix_breaks": None,
        "cmd_fail_rate": None,
        "tool_error_rate": None,
        "repeat_warnings": None,
        "skill_calls": None,
        "mcp_calls": None,
        "verify_coverage_rate": None,
        "first_pass_verify_rate": None,
        "retry_count": None,
        "finish_length_count": None,
        "edit_churn_lines": None,
        "cost_usd": None,
    }
    if not session_id:
        return stats
    try:
        from xsgent.agent.session import SessionStore
    except ImportError:
        return stats
    store = SessionStore()
    path = store.path_for(session_id)
    if not path.is_file():
        return stats
    turns = tool_calls = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if event.get("type") == "message" else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            turns += 1
            tool_calls += len(message.get("tool_calls") or [])
    stats.update(turns=turns, tool_calls=tool_calls)
    try:
        from xsgent.app.audit import build_session_audit

        audit = build_session_audit(store, session_id)
        active_ms = audit["timing"]["active_ms"]
        cmd_total = audit["commands"]["total"]
        cmd_fail = audit["commands"]["failed"] + audit["commands"]["timeout"]
        tool_total = audit["tools"]["total"]
        outcome = audit.get("outcome_and_rework") or {}
        evl = outcome.get("edit_verify_loop") or {}
        churn = outcome.get("edit_churn") or {}
        lr = audit.get("llm_reliability") or {}
        cost_obj = (audit.get("tokens_and_cost") or {}).get("cost")
        cost_usd: float | None = None
        if isinstance(cost_obj, dict) and str(cost_obj.get("currency") or "USD").upper() == "USD":
            raw_total = cost_obj.get("total_cost")
            if isinstance(raw_total, int | float):
                cost_usd = round(float(raw_total), 6)
        stats.update(
            active_s=round(active_ms / 1000, 2) if isinstance(active_ms, int | float) else None,
            cache_hit_rate=audit["context_and_cache"]["cache_hit_rate"],
            prefix_breaks=len(audit["context_and_cache"]["prefix_breaks"]),
            cmd_fail_rate=round(cmd_fail / cmd_total, 4) if cmd_total else None,
            tool_error_rate=round(audit["tools"]["errors"] / tool_total, 4) if tool_total else None,
            repeat_warnings=audit["tools"]["repeat_warnings"],
            skill_calls=sum(audit["skills"]["by_channel"].values()),
            mcp_calls=sum(s["calls"] for s in audit["mcp"]["servers"]),
            verify_coverage_rate=evl.get("verify_coverage_rate"),
            first_pass_verify_rate=evl.get("first_pass_verify_rate"),
            retry_count=(lr.get("retries") or {}).get("total_retry_count"),
            finish_length_count=(lr.get("finish_reasons") or {}).get("length_truncations"),
            edit_churn_lines=churn.get("gross_lines_changed"),
            cost_usd=cost_usd,
        )
    except Exception:
        pass
    return stats


def run_task(task: Task, *, attempt: int, model: str | None, permission: str, keep: bool) -> dict:
    """在临时工作区里跑一次 xsgent，然后运行检查。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"xsgent-eval-{task.id}-"))
    workspace = tmp / "work"
    prepare_workspace(task, workspace)
    command = [
        *xsgent_command(),
        "run",
        "--output-format",
        "json",
        "--permission",
        permission,
        "--cwd",
        str(workspace),
        task.prompt,
    ]
    env = dict(os.environ)
    if model:
        env["XSGENT_MODEL"] = model
    record: dict[str, Any] = {"task": task.id, "attempt": attempt, "workspace": str(workspace)}
    started = time.monotonic()
    payload: dict[str, Any] = {}
    try:
        proc = subprocess.run(
            command,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=task.timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        record["exit_code"] = proc.returncode
        try:
            payload = (
                json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
            )
        except json.JSONDecodeError:
            payload = {}
        if not payload:
            record["error"] = (proc.stderr.strip() or "没有 JSON 输出")[-MAX_CHECK_OUTPUT:]
        elif payload.get("is_error"):
            record["error"] = payload.get("error")
    except subprocess.TimeoutExpired:
        record["exit_code"] = None
        record["error"] = f"超时（{task.timeout}s）"
    record["duration_s"] = round(time.monotonic() - started, 2)
    raw_usage = payload.get("usage")
    if isinstance(raw_usage, dict) and any(
        isinstance(raw_usage.get(key), int | float)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    ):
        record["tokens"] = {
            key: int(raw_usage.get(key, 0))
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
    else:
        record["tokens"] = None
    record.update(session_stats(payload.get("session_id")))
    answer = payload.get("result") or ""
    check = run_check(task, workspace, answer)
    execution_ok = record.get("exit_code") == 0 and not record.get("error")
    record["execution_ok"] = execution_ok
    record["artifact_ok"] = check.passed
    record["verification_ok"] = check.passed
    record["passed"] = bool(execution_ok and check.passed)
    record["check_output"] = check.output
    record["answer"] = answer[-MAX_CHECK_OUTPUT:]
    if not keep:
        shutil.rmtree(tmp, ignore_errors=True)
        record.pop("workspace")
    return record


# ---------------- 汇总与对比 ----------------


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize(results: list[dict]) -> dict[str, dict[str, Any]]:
    """按任务汇总：通过率、pass@k、pass^k、平均 token/费用、轮数、工具与耗时；另加 __all__。"""
    groups: dict[str, list[dict]] = {}
    for record in results:
        groups.setdefault(record["task"], []).append(record)
    summary: dict[str, dict[str, Any]] = {}
    for name, records in sorted(groups.items()):
        if not records:
            continue
        tok_vals = [
            r["tokens"]["total_tokens"]
            for r in records
            if isinstance(r.get("tokens"), dict)
            and isinstance(r["tokens"].get("total_tokens"), int | float)
        ]
        summary[name] = {
            "runs": len(records),
            "pass_rate": sum(1 for r in records if r.get("passed")) / len(records),
            "execution_ok_rate": (
                sum(1 for r in records if r.get("execution_ok", True)) / len(records)
            ),
            "pass_at_k": 1.0 if any(r.get("passed") for r in records) else 0.0,
            "pass_pow_k": 1.0 if all(r.get("passed") for r in records) else 0.0,
            "tokens": _mean(tok_vals),
            "usage_coverage": len(tok_vals) / len(records),
            "cost": _mean(
                [
                    float(r["cost_usd"])
                    for r in records
                    if isinstance(r.get("cost_usd"), int | float)
                ]
            ),
            "turns": _mean([r["turns"] for r in records if r.get("turns") is not None]),
            "tool_calls": _mean(
                [r["tool_calls"] for r in records if r.get("tool_calls") is not None]
            ),
            "duration_s": _mean([r["duration_s"] for r in records]),
            "active_s": _mean([r["active_s"] for r in records if r.get("active_s") is not None]),
            "cache_hit_rate": _mean(
                [r["cache_hit_rate"] for r in records if r.get("cache_hit_rate") is not None]
            ),
            "cmd_fail_rate": _mean(
                [r["cmd_fail_rate"] for r in records if r.get("cmd_fail_rate") is not None]
            ),
            "tool_error_rate": _mean(
                [r["tool_error_rate"] for r in records if r.get("tool_error_rate") is not None]
            ),
            "prefix_breaks": _mean(
                [r["prefix_breaks"] for r in records if r.get("prefix_breaks") is not None]
            ),
            "verify_coverage_rate": _mean(
                [
                    float(r["verify_coverage_rate"])
                    for r in records
                    if isinstance(r.get("verify_coverage_rate"), int | float)
                ]
            ),
            "retry_count": _mean(
                [
                    float(r["retry_count"])
                    for r in records
                    if isinstance(r.get("retry_count"), int | float)
                ]
            ),
            "finish_length_count": _mean(
                [
                    float(r["finish_length_count"])
                    for r in records
                    if isinstance(r.get("finish_length_count"), int | float)
                ]
            ),
        }
    if results:
        task_items = [summary[name] for name in sorted(groups) if name in summary]
        all_tok_vals = [
            r["tokens"]["total_tokens"]
            for r in results
            if isinstance(r.get("tokens"), dict)
            and isinstance(r["tokens"].get("total_tokens"), int | float)
        ]
        summary["__all__"] = {
            "runs": len(results),
            "pass_rate": sum(1 for r in results if r.get("passed")) / len(results),
            "execution_ok_rate": (
                sum(1 for r in results if r.get("execution_ok", True)) / len(results)
            ),
            "pass_at_k": _mean([item["pass_at_k"] for item in task_items]),
            "pass_pow_k": _mean([item["pass_pow_k"] for item in task_items]),
            "tokens": _mean(all_tok_vals),
            "usage_coverage": len(all_tok_vals) / len(results),
            "cost": _mean(
                [
                    float(r["cost_usd"])
                    for r in results
                    if isinstance(r.get("cost_usd"), int | float)
                ]
            ),
            "turns": _mean([r["turns"] for r in results if r.get("turns") is not None]),
            "tool_calls": _mean(
                [r["tool_calls"] for r in results if r.get("tool_calls") is not None]
            ),
            "duration_s": _mean([r["duration_s"] for r in results]),
            "active_s": _mean([r["active_s"] for r in results if r.get("active_s") is not None]),
            "cache_hit_rate": _mean(
                [r["cache_hit_rate"] for r in results if r.get("cache_hit_rate") is not None]
            ),
            "cmd_fail_rate": _mean(
                [r["cmd_fail_rate"] for r in results if r.get("cmd_fail_rate") is not None]
            ),
            "tool_error_rate": _mean(
                [r["tool_error_rate"] for r in results if r.get("tool_error_rate") is not None]
            ),
            "prefix_breaks": _mean(
                [r["prefix_breaks"] for r in results if r.get("prefix_breaks") is not None]
            ),
            "verify_coverage_rate": _mean(
                [
                    float(r["verify_coverage_rate"])
                    for r in results
                    if isinstance(r.get("verify_coverage_rate"), int | float)
                ]
            ),
            "retry_count": _mean(
                [
                    float(r["retry_count"])
                    for r in results
                    if isinstance(r.get("retry_count"), int | float)
                ]
            ),
            "finish_length_count": _mean(
                [
                    float(r["finish_length_count"])
                    for r in results
                    if isinstance(r.get("finish_length_count"), int | float)
                ]
            ),
        }
    return summary


def _fmt(value: float | None, digits: int = 0) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}"


def format_table(summary: dict[str, dict[str, Any]]) -> str:
    has_repeat = any(item.get("runs", 0) > 1 for k, item in summary.items() if k != "__all__")
    has_cost = any(item.get("cost") is not None for item in summary.values())
    header = f"{'任务':<28}{'次数':>6}{'通过率':>8}"
    if has_repeat:
        header += f"{'pass^k':>8}{'pass@k':>8}"
    header += f"{'token':>10}"
    if has_cost:
        header += f"{'费用$':>9}"
    header += f"{'轮数':>7}{'工具':>7}{'耗时s':>8}"
    rows = [header, "-" * len(header)]
    for name, item in summary.items():
        line = (
            f"{('合计' if name == '__all__' else name):<28}"
            f"{item['runs']:>6}{item['pass_rate'] * 100:>7.0f}%"
        )
        if has_repeat:
            pk_pow = item.get("pass_pow_k")
            pk_at = item.get("pass_at_k")
            line += (
                f"{(f'{pk_pow * 100:.0f}%' if pk_pow is not None else '-'):>8}"
                f"{(f'{pk_at * 100:.0f}%' if pk_at is not None else '-'):>8}"
            )
        line += f"{_fmt(item['tokens']):>10}"
        if has_cost:
            line += f"{_fmt(item.get('cost'), 4):>9}"
        line += (
            f"{_fmt(item['turns'], 1):>7}{_fmt(item['tool_calls'], 1):>7}"
            f"{_fmt(item['duration_s'], 1):>8}"
        )
        rows.append(line)
    return "\n".join(rows)


def _delta(old: float | None, new: float | None, digits: int = 0, pct: bool = False) -> str:
    if old is None or new is None:
        return f"{_fmt(old, digits)}→{_fmt(new, digits)}"
    diff = new - old
    if pct:
        return f"{old * 100:.0f}%→{new * 100:.0f}% ({diff * 100:+.0f})"
    rel = f" {diff / old * 100:+.0f}%" if old else ""
    return f"{old:.{digits}f}→{new:.{digits}f}{rel}"


def compare(old_path: Path, new_path: Path) -> str:
    """对比两次结果文件，逐任务打印通过率、pass^k/pass@k、token、费用、轮数、工具调用的变化。"""
    old = json.loads(old_path.read_text(encoding="utf-8"))
    new = json.loads(new_path.read_text(encoding="utf-8"))
    old_summary = old.get("summary") or summarize(old.get("results", []))
    new_summary = new.get("summary") or summarize(new.get("results", []))
    names = [n for n in new_summary if n in old_summary and n != "__all__"]
    has_repeat = any(
        s.get("runs", 0) > 1
        for d in (old_summary, new_summary)
        for k, s in d.items()
        if k != "__all__"
    )
    rows = [f"对比：{old_path.name} → {new_path.name}"]
    for name in [*names, "__all__"]:
        if name not in old_summary or name not in new_summary:
            continue
        a, b = old_summary[name], new_summary[name]
        extras: list[str] = []
        if has_repeat and (
            a.get("pass_pow_k") is not None or b.get("pass_pow_k") is not None
        ):
            extras.append(f"pass^k {_delta(a.get('pass_pow_k'), b.get('pass_pow_k'), pct=True)}")
            extras.append(f"pass@k {_delta(a.get('pass_at_k'), b.get('pass_at_k'), pct=True)}")
        if a.get("cost") is not None or b.get("cost") is not None:
            extras.append(f"费用$ {_delta(a.get('cost'), b.get('cost'), 4)}")
        if a.get("cache_hit_rate") is not None or b.get("cache_hit_rate") is not None:
            extras.append(
                f"缓存 {_delta(a.get('cache_hit_rate'), b.get('cache_hit_rate'), pct=True)}"
            )
        if a.get("cmd_fail_rate") is not None or b.get("cmd_fail_rate") is not None:
            extras.append(
                f"命令失败 {_delta(a.get('cmd_fail_rate'), b.get('cmd_fail_rate'), pct=True)}"
            )
        if a.get("active_s") is not None or b.get("active_s") is not None:
            extras.append(f"主动s {_delta(a.get('active_s'), b.get('active_s'), 1)}")
        if a.get("verify_coverage_rate") is not None or b.get("verify_coverage_rate") is not None:
            ver_delta = _delta(
                a.get("verify_coverage_rate"), b.get("verify_coverage_rate"), pct=True
            )
            extras.append(f"验证覆盖 {ver_delta}")
        if a.get("retry_count") is not None or b.get("retry_count") is not None:
            extras.append(f"重试 {_delta(a.get('retry_count'), b.get('retry_count'), 1)}")
        extra_str = (" | " + " | ".join(extras)) if extras else ""
        rows.append(
            f"{('合计' if name == '__all__' else name):<28}"
            f" 通过 {_delta(a['pass_rate'], b['pass_rate'], pct=True)}"
            f" | token {_delta(a['tokens'], b['tokens'])}"
            f" | 轮数 {_delta(a['turns'], b['turns'], 1)}"
            f" | 工具 {_delta(a['tool_calls'], b['tool_calls'], 1)}"
            f"{extra_str}"
        )
    only = sorted(set(old_summary) ^ set(new_summary))
    if only:
        rows.append(f"只在一边出现的任务：{', '.join(only)}")
    return "\n".join(rows)


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=EVALS_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return proc.stdout.strip() or None


# ---------------- 命令行 ----------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xsgent 评测运行器")
    parser.add_argument("--filter", help="只跑 id 含这些子串的任务（逗号分隔）")
    parser.add_argument("--repeat", type=int, default=1, help="每个任务重复次数")
    parser.add_argument("--model", help="使用的模型（通过 XSGENT_MODEL 传给 xsgent）")
    parser.add_argument("--permission", default=DEFAULT_PERMISSION, help="xsgent 权限预设")
    parser.add_argument("--dry-run", action="store_true", help="不调用模型，只校验任务与检查脚本")
    parser.add_argument("--keep", action="store_true", help="保留临时工作区（结果里记录路径）")
    parser.add_argument(
        "--output", type=Path, help="结果文件路径（默认 evals/results/<时间>.json）"
    )
    parser.add_argument(
        "--compare", nargs=2, type=Path, metavar=("OLD", "NEW"), help="对比两个结果文件"
    )
    args = parser.parse_args(argv)

    if args.compare:
        print(compare(*args.compare))
        return 0
    try:
        tasks = discover_tasks(args.filter)
    except TaskError as exc:
        print(f"任务文件错误：{exc}", file=sys.stderr)
        return 2
    if not tasks:
        print("没有匹配的任务", file=sys.stderr)
        return 2

    if args.dry_run:
        failed = 0
        for task in tasks:
            result = dry_run_task(task)
            if result.skipped:
                print(f"跳过  {task.id}（{result.skipped}）")
            elif result.ok:
                print(f"通过  {task.id}")
            else:
                failed += 1
                print(f"失败  {task.id}")
                for problem in result.problems:
                    print(f"      {problem}")
        print(f"\n{len(tasks)} 个任务，{failed} 个校验失败")
        return 1 if failed else 0

    results: list[dict] = []
    for task in tasks:
        missing = task.missing_requirements()
        if missing:
            print(f"跳过 {task.id}：缺少 {', '.join(missing)}", file=sys.stderr)
            continue
        for attempt in range(1, args.repeat + 1):
            print(f"运行 {task.id} #{attempt} …", file=sys.stderr, flush=True)
            record = run_task(
                task, attempt=attempt, model=args.model, permission=args.permission, keep=args.keep
            )
            mark = "通过" if record["passed"] else "失败"
            print(
                f"  {mark}  token={record['tokens']['total_tokens']} "
                f"轮数={record.get('turns')} 工具={record.get('tool_calls')} "
                f"耗时={record['duration_s']}s",
                file=sys.stderr,
            )
            results.append(record)
    summary = summarize(results)
    report = {
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model": args.model or os.environ.get("XSGENT_MODEL"),
        "git_commit": _git_commit(),
        "repeat": args.repeat,
        "results": results,
        "summary": summary,
    }
    output = args.output or RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(format_table(summary))
    print(f"\n结果已写入 {output}")
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
