"""xsgent 评测运行器：固定任务 + 检查脚本，统计通过率、token、轮数、工具调用数与耗时。

用法（在仓库根目录）::

    uv run python evals/run.py              # 跑全部任务，结果写到 evals/results/<时间戳>.json
    uv run python evals/run.py --filter py- --repeat 3 --model gpt-4.1
    uv run python evals/run.py --tag hard --difficulty hard
    uv run python evals/run.py --dry-run    # 不调用模型：检查脚本须对参考解通过、对初始文件失败
    uv run python evals/run.py --strict-dry-run  # 缺少 requires 视为失败
    uv run python evals/run.py --max-cost-usd 2.0 --max-tokens 500000 --resume prev.json
    uv run python evals/run.py --compare old.json new.json   # 改动前后对比

每个任务是 ``evals/tasks/<id>/``：

- ``task.toml``：``prompt``、``timeout``（秒）、``check``（检查命令）、可选 ``title``、``requires``
  （需要的可执行文件，如 cmake；缺少时普通模式跳过，严格模式报错）、``tags``（字符串列表）、
  ``difficulty``（默认 ``medium``，推荐 ``easy`` / ``medium`` / ``hard``）；
- ``files/``：初始工作区，复制到临时目录后 ``git init`` + 提交，再在里面运行 ``xsgent run``；
- ``solution/``：参考解，覆盖到 ``files/`` 之上即为正确结果；``solution/ANSWER.txt`` 是参考回答
  （只问答、不改文件的任务用）；
- ``provenance.json``（可选）：由 ``to-eval`` 等工具生成的来源与脱敏元数据；
- 检查脚本（通常是 ``check.py``）放在任务目录里、不复制进工作区，模型看不到。

检查命令里的 ``{python}`` 替换为当前解释器、``{task_dir}`` 替换为任务目录；它在工作区里运行，
环境变量 ``EVAL_ANSWER_FILE`` 指向保存了模型最终回答的文件、``EVAL_TASK_DIR`` 指向任务目录。
退出码 0 表示通过。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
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
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from xsgent.config import ModelPrice

EVALS_DIR = Path(__file__).resolve().parent
TASKS_DIR = EVALS_DIR / "tasks"
if (EVALS_DIR / "bundle-files.json").is_file():
    from xsgent.paths import xsgent_home

    RESULTS_DIR = xsgent_home() / "evaluations" / "cli-results"
else:
    RESULTS_DIR = EVALS_DIR / "results"
ANSWER_NAME = "ANSWER.txt"
DEFAULT_PERMISSION = "workspace-write"  # xsgent run --permission 的预设名
CHECK_TIMEOUT = 300
MAX_CHECK_OUTPUT = 2000
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
SCHEMA_VERSION = 2
EXIT_DRAFT_TODO = 2
WILSON_Z_95 = 1.959963984540054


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
    tags: list[str] = field(default_factory=list)
    difficulty: str = "medium"
    provenance: dict[str, Any] | None = None

    @property
    def files_dir(self) -> Path:
        return self.dir / "files"

    @property
    def solution_dir(self) -> Path:
        return self.dir / "solution"

    def missing_requirements(self) -> list[str]:
        return [name for name in self.requires if shutil.which(name) is None]

    def is_draft_skeleton(self) -> bool:
        """判断任务是否为尚未补全的 to-eval 草稿骨架。"""
        if isinstance(self.provenance, dict) and self.provenance.get("draft") is True:
            return True
        check_path = self.dir / "check.py"
        if check_path.is_file():
            try:
                content = check_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
            if "EXIT_DRAFT_TODO = 2" in content:
                return True
        return False


def _load_provenance(task_dir: Path) -> dict[str, Any] | None:
    prov_path = task_dir / "provenance.json"
    if not prov_path.is_file():
        return None
    try:
        data = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"{task_dir.name}：provenance.json 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise TaskError(f"{task_dir.name}：provenance.json 必须是 JSON 对象")
    return data


def load_task(task_dir: Path) -> Task:
    """读取并校验一个任务目录。"""
    toml_path = task_dir / "task.toml"
    if not toml_path.is_file():
        raise TaskError(f"{task_dir.name}：缺少 task.toml")
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise TaskError(f"{task_dir.name}：task.toml 解析失败：{exc}") from exc
    known = {"prompt", "check", "timeout", "title", "requires", "tags", "difficulty"}
    unknown = set(data) - known
    if unknown:
        raise TaskError(f"{task_dir.name}：未知字段 {sorted(unknown)}")
    prompt = data.get("prompt")
    check = data.get("check")
    timeout = data.get("timeout", 600)
    requires = data.get("requires", [])
    tags = data.get("tags", [])
    difficulty = data.get("difficulty", "medium")
    if not isinstance(prompt, str) or not prompt.strip():
        raise TaskError(f"{task_dir.name}：prompt 必须是非空字符串")
    if not isinstance(check, str) or not check.strip():
        raise TaskError(f"{task_dir.name}：check 必须是非空字符串")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
        raise TaskError(f"{task_dir.name}：timeout 必须是正整数（秒）")
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
        raise TaskError(f"{task_dir.name}：requires 必须是字符串列表")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise TaskError(f"{task_dir.name}：tags 必须是字符串列表")
    if not isinstance(difficulty, str) or not difficulty.strip():
        raise TaskError(f"{task_dir.name}：difficulty 必须是非空字符串")
    task = Task(
        id=task_dir.name,
        dir=task_dir,
        prompt=prompt.strip(),
        check=check.strip(),
        timeout=timeout,
        title=str(data.get("title", "")),
        requires=list(requires),
        tags=list(tags),
        difficulty=difficulty.strip().lower(),
        provenance=_load_provenance(task_dir),
    )
    if not task.files_dir.is_dir():
        raise TaskError(f"{task.id}：缺少 files/ 目录")
    if not task.solution_dir.is_dir():
        raise TaskError(f"{task.id}：缺少 solution/ 目录（参考解）")
    return task


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def discover_tasks(
    pattern: str | None = None,
    *,
    tags: str | list[str] | None = None,
    difficulty: str | list[str] | None = None,
) -> list[Task]:
    """列出全部任务（按 id 排序）；支持按 id 子串、tag（任一命中）与 difficulty 过滤。"""
    wanted = _split_csv(pattern)
    wanted_tags = (
        {t.lower() for t in _split_csv(tags)}
        if isinstance(tags, str)
        else {t.strip().lower() for t in (tags or []) if t.strip()}
    )
    wanted_diffs = (
        {d.lower() for d in _split_csv(difficulty)}
        if isinstance(difficulty, str)
        else {d.strip().lower() for d in (difficulty or []) if d.strip()}
    )
    tasks: list[Task] = []
    for task_dir in sorted(p for p in TASKS_DIR.iterdir() if p.is_dir()):
        if task_dir.name.startswith((".", "_")):
            continue
        if wanted and not any(w in task_dir.name for w in wanted):
            continue
        task = load_task(task_dir)
        if wanted_tags and not ({t.lower() for t in task.tags} & wanted_tags):
            continue
        if wanted_diffs and task.difficulty.lower() not in wanted_diffs:
            continue
        tasks.append(task)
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
        # 评测运行时的自有过程文件不能让已审核的源代码版本持续抖动。
        # 初始文件先提交，因而即使夹具包含这些路径，任何已有文件变更仍会被追踪。
        exclude = dest / ".git" / "info" / "exclude"
        if exclude.is_file():
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write(
                    "\n/.xsgent/handoffs/\n/.xsgent/task-leases.json\n"
                    "/.xsgent/task-leases.json.lock\n"
                )



def reference_answer(task: Task) -> str:
    path = task.solution_dir / ANSWER_NAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


@dataclass
class CheckResult:
    passed: bool
    output: str
    returncode: int | None = None


def run_eval_process(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """Run in an owned process group; drain via temp files and bound retained output.

    Reuse the Harness tree-termination implementation, including Windows
    taskkill fallback. The parent is always settled before callers delete the
    workspace, even on timeout or KeyboardInterrupt.
    """
    from xsgent.agent.process_runtime import decode_process_output, terminate_process_tree
    from xsgent.winconsole import IS_WINDOWS, hidden_window_kwargs

    async def execute(stdout, stderr) -> int:
        options: dict[str, Any] = (
            hidden_window_kwargs(new_process_group=True)
            if IS_WINDOWS
            else {"start_new_session": True}
        )
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            **options,
        )
        try:
            return await asyncio.wait_for(proc.wait(), timeout=timeout)
        except TimeoutError as exc:
            raise subprocess.TimeoutExpired(command, timeout) from exc
        finally:
            await terminate_process_tree(proc)
            await proc.wait()

    def tail(handle) -> str:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - MAX_CAPTURE_BYTES))
        return decode_process_output(handle.read(MAX_CAPTURE_BYTES))

    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        code = asyncio.run(execute(stdout, stderr))
        return subprocess.CompletedProcess(command, code, tail(stdout), tail(stderr))


def run_check(task: Task, workspace: Path, answer: str) -> CheckResult:
    """在工作区里运行检查命令；回答通过 EVAL_ANSWER_FILE 传给它。"""
    command = task.check.replace("{python}", shlex.quote(sys.executable)).replace(
        "{task_dir}", shlex.quote(str(task.dir))
    )
    with tempfile.TemporaryDirectory(prefix="xsgent-eval-answer-") as scratch:
        answer_file = Path(scratch) / "answer.txt"
        answer_file.write_text(answer, encoding="utf-8")
        from xsgent.agent.process_environment import build_target_env

        env = build_target_env(private_home=scratch, env_tmp_dir=scratch).env
        env.update(
            EVAL_ANSWER_FILE=str(answer_file),
            EVAL_TASK_DIR=str(task.dir),
            PYTHONDONTWRITEBYTECODE="1",
        )
        try:
            proc = run_eval_process(
                shlex.split(command),
                cwd=workspace,
                env=env,
                timeout=CHECK_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(False, f"检查超时（{CHECK_TIMEOUT}s）", returncode=None)
        except OSError as exc:
            return CheckResult(False, f"无法运行检查命令：{exc}", returncode=None)
    output = (proc.stdout + proc.stderr).strip()
    return CheckResult(proc.returncode == 0, output[-MAX_CHECK_OUTPUT:], returncode=proc.returncode)


@dataclass
class DryRunResult:
    task: str
    ok: bool
    skipped: str = ""
    draft: bool = False
    problems: list[str] = field(default_factory=list)


def dry_run_task(task: Task, *, strict: bool = False) -> DryRunResult:
    """不调用模型：检查脚本必须对原始文件失败、对参考解通过。

    对 ``to-eval`` 生成的待补全草稿骨架标记 ``draft=True``，普通模式不视为失败；
    ``strict=True`` 时缺少 ``requires`` 会视为校验失败而非静默跳过。
    """
    missing = task.missing_requirements()
    if missing:
        msg = f"缺少 {', '.join(missing)}"
        if strict:
            return DryRunResult(task.id, ok=False, skipped=msg, problems=[msg])
        return DryRunResult(task.id, ok=True, skipped=msg)
    if task.is_draft_skeleton():
        return DryRunResult(task.id, ok=True, draft=True)
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix=f"xsgent-eval-{task.id}-") as tmp:
        base = Path(tmp)
        original = base / "original"
        prepare_workspace(task, original, git=False)
        before = run_check(task, original, "")
        if before.returncode == EXIT_DRAFT_TODO and "TODO" in before.output:
            return DryRunResult(task.id, ok=True, draft=True)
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


def _normalize_usage(raw: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    if not any(
        isinstance(raw.get(key), int | float) and not isinstance(raw.get(key), bool)
        for key in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cached_tokens",
            "reasoning_tokens",
        )
    ):
        return None
    prompt = int(raw.get("prompt_tokens") or 0)
    completion = int(raw.get("completion_tokens") or 0)
    total = int(raw.get("total_tokens") or (prompt + completion))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": int(raw.get("cached_tokens") or 0),
        "reasoning_tokens": int(raw.get("reasoning_tokens") or 0),
    }


def _fmt_tokens(tokens: Any) -> str:
    if isinstance(tokens, dict):
        total = tokens.get("total_tokens")
        if isinstance(total, int | float) and not isinstance(total, bool):
            return str(int(total))
    return "—"


def session_stats(
    session_id: str | None,
    *,
    sessions_dir: Path | None = None,
    price: ModelPrice | None = None,
) -> dict[str, Any]:
    """从会话文件统计轮数、工具调用数、主+子代理合计 token 与审计遥测指标。

    ``sessions_dir`` 为空时读默认会话目录；评测运行会传入隔离临时目录。
    """
    stats: dict[str, Any] = {
        "turns": None,
        "tool_calls": None,
        "active_s": None,
        "cache_hit_rate": None,
        "prefix_breaks": None,
        "cmd_fail_rate": None,
        "tool_error_rate": None,
        "duplicate_read_rate": None,
        "read_evidence_coverage": None,
        "read_dedup_hit_rate": None,
        "first_edit_success_rate": None,
        "repeat_warnings": None,
        "skill_calls": None,
        "mcp_calls": None,
        "verify_coverage_rate": None,
        "first_pass_verify_rate": None,
        "retry_count": None,
        "finish_length_count": None,
        "edit_churn_lines": None,
        "cost_usd": None,
        "cost_complete": None,
        "combined_tokens": None,
        "main_tokens": None,
        "subagent_tokens": None,
    }
    if not session_id:
        return stats
    try:
        from xsgent.agent.session import SessionStore
    except ImportError:
        return stats
    store = SessionStore(sessions_dir)
    path = store.path_for(session_id)
    if not path.is_file():
        return stats
    turns = tool_calls = 0
    for line in store.iter_lines(session_id):
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeError):
            continue
        message = event.get("message") if event.get("type") == "message" else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            turns += 1
            tool_calls += len(message.get("tool_calls") or [])
    stats.update(turns=turns, tool_calls=tool_calls)
    try:
        from xsgent.app.audit import build_session_audit

        audit = build_session_audit(store, session_id, price=price)
        active_ms = audit["timing"]["active_ms"]
        cmd_total = audit["commands"]["total"]
        cmd_fail = audit["commands"]["failed"] + audit["commands"]["timeout"]
        tool_total = audit["tools"]["total"]
        outcome = audit.get("outcome_and_rework") or {}
        evl = outcome.get("edit_verify_loop") or {}
        churn = outcome.get("edit_churn") or {}
        lr = audit.get("llm_reliability") or {}
        tc = audit.get("tokens_and_cost") or {}
        combined_norm = _normalize_usage(tc.get("combined"))
        main_norm = _normalize_usage(tc.get("main"))
        sub_norm = _normalize_usage(tc.get("subagents"))
        cost_obj = tc.get("cost")
        cost_usd: float | None = None
        if isinstance(cost_obj, dict) and str(cost_obj.get("currency") or "USD").upper() == "USD":
            raw_total = cost_obj.get("total_cost")
            if isinstance(raw_total, int | float) and not isinstance(raw_total, bool):
                cost_usd = round(float(raw_total), 6)
        cov_obj = tc.get("cost_coverage")
        cost_complete = (
            bool(cov_obj.get("complete"))
            if isinstance(cov_obj, dict) and "complete" in cov_obj
            else None
        )
        stats.update(
            active_s=round(active_ms / 1000, 2) if isinstance(active_ms, int | float) else None,
            cache_hit_rate=audit["context_and_cache"]["cache_hit_rate"],
            prefix_breaks=len(audit["context_and_cache"]["prefix_breaks"]),
            cmd_fail_rate=round(cmd_fail / cmd_total, 4) if cmd_total else None,
            tool_error_rate=round(audit["tools"]["errors"] / tool_total, 4) if tool_total else None,
            duplicate_read_rate=audit["tools"].get("duplicate_read_rate"),
            read_evidence_coverage=audit["tools"].get("read_evidence_coverage"),
            read_dedup_hit_rate=audit["tools"].get("read_dedup_hit_rate"),
            first_edit_success_rate=audit["tools"].get("first_edit_success_rate"),
            repeat_warnings=audit["tools"]["repeat_warnings"],
            skill_calls=sum(audit["skills"]["by_channel"].values()),
            mcp_calls=sum(s["calls"] for s in audit["mcp"]["servers"]),
            verify_coverage_rate=evl.get("verify_coverage_rate"),
            first_pass_verify_rate=evl.get("first_pass_verify_rate"),
            retry_count=(lr.get("retries") or {}).get("total_retry_count"),
            finish_length_count=(lr.get("finish_reasons") or {}).get("length_truncations"),
            edit_churn_lines=churn.get("gross_lines_changed"),
            cost_usd=cost_usd,
            cost_complete=cost_complete,
            combined_tokens=combined_norm,
            main_tokens=main_norm["total_tokens"] if main_norm is not None else None,
            subagent_tokens=sub_norm["total_tokens"] if sub_norm is not None else None,
        )
    except Exception:
        pass
    return stats


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_hash(directory: Path) -> str:
    """Fingerprint paths and bytes, excluding generated caches."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        rel = path.relative_to(directory)
        if "__pycache__" in rel.parts or ".git" in rel.parts or path.suffix == ".pyc":
            continue
        # Length/field framing via JSON prevents ambiguities between files.
        fingerprint = (
            ["symlink", os.readlink(path)] if path.is_symlink() else ["file", _hash_file(path)]
        )
        digest.update(json.dumps([rel.as_posix(), fingerprint], ensure_ascii=False).encode())
    return digest.hexdigest()


def compute_task_set_hash(tasks: list[Task]) -> str:
    digest = hashlib.sha256()
    for task in sorted(tasks, key=lambda item: item.id):
        digest.update(json.dumps([task.id, _tree_hash(task.dir)], ensure_ascii=False).encode())
    return digest.hexdigest()


def _resume_fingerprint(
    tasks: list[Task],
    args: argparse.Namespace,
    harness: dict[str, Any],
    prices: dict[str, Any],
    effective_model: str | None,
) -> dict[str, Any]:
    """Freeze actual task/checker contents, evaluator/harness and launch parameters.

    Provider route variables are hashed, not written in cleartext. A prior
    legacy report lacking this fingerprint is not safe to append to.
    """
    command = xsgent_command()
    command_files = []
    for arg in command:
        candidate = Path(arg)
        if candidate.is_file():
            command_files.append(_hash_file(candidate))
    route_environment = {
        name: os.environ.get(name)
        for name in (
            "XSGENT_PROVIDER",
            "XSGENT_BASE_URL",
            "OPENAI_BASE_URL",
            "ANTHROPIC_BASE_URL",
            "XSGENT_REASONING_EFFORT",
            "XSGENT_TEMPERATURE",
            "XSGENT_SEED",
        )
    }
    route_hash = hashlib.sha256(json.dumps(route_environment, sort_keys=True).encode()).hexdigest()
    return {
        "task_set_hash": compute_task_set_hash(tasks),
        "agents_md_bootstrap_disabled": True,
        "task_order": [task.id for task in tasks],
        "model": effective_model,
        "seed": args.seed,
        "temperature": args.temperature,
        "permission": args.permission,
        "repeat": args.repeat,
        "harness": harness,
        "harness_source_hash": _tree_hash(EVALS_DIR.parent / "src"),
        "evaluator_hash": _hash_file(Path(__file__)),
        "checklib_hash": _hash_file(EVALS_DIR / "checklib.py"),
        "command_hash": hashlib.sha256(
            json.dumps([command, command_files], ensure_ascii=False).encode()
        ).hexdigest(),
        "route_hash": route_hash,
        "price_snapshot": prices,
    }


@contextlib.contextmanager
def _exclusive_checkpoint(path: Path):
    """OS-held lease; kernel releases after death, no stale pid-file guessing."""
    from xsgent.agent.storage.locks import acquire_io_lock

    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not acquire_io_lock(fd, exclusive=True, blocking=False):
            raise ValueError("评测检查点已被其他进程持有")
        yield
    finally:
        os.close(fd)


def _read_harness_fingerprint() -> dict[str, Any]:
    try:
        from xsgent.agent.telemetry import harness_fingerprint

        return harness_fingerprint()
    except Exception:
        return {
            "xsgent_version": "unknown",
            "harness_git_sha": _git_commit(),
            "harness_dirty": False,
            "harness_source_hash": None,
        }


def _read_price_snapshot() -> dict[str, dict[str, float | None]]:
    try:
        from xsgent.agent.magpie_prices import magpie_prices

        prices = magpie_prices()
        return {
            model: {
                "input_per_million": float(p.input_per_million),
                "output_per_million": float(p.output_per_million),
                "cached_input_per_million": (
                    float(p.cached_input_per_million)
                    if p.cached_input_per_million is not None
                    else None
                ),
            }
            for model, p in sorted(prices.items())
        }
    except Exception:
        return {}


EVAL_WORKSPACE_SCOPE_NOTE = (
    "[eval workspace rule] Stay strictly within the files allowed by the task; "
    "do not create extra project instruction files such as AGENTS.md or XSGENT.md."
)


def build_eval_subprocess_env(
    home: Path,
    *,
    base_env: dict[str, str] | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    temperature: float | None = None,
    seed: int | None = None,
    require_verifier_checks: bool = False,
) -> dict[str, str]:
    """构造隔离评测子进程环境：不修改全局 os.environ，且强制禁用 AGENTS.md 自动初始化。"""
    env = dict(os.environ if base_env is None else base_env)
    env["XSGENT_HOME"] = str(home)
    env["XSGENT_DISABLE_AGENTS_MD_BOOTSTRAP"] = "1"
    env["XSGENT_EVAL_ISOLATED_RUNTIME"] = "1"
    env.pop("XSGENT_EVAL_FIXED_MODEL", None)
    # Explicit false overrides frozen user config as well as inherited environment.
    env["XSGENT_BRANCH_REQUIRE_VERIFIER_CHECKS"] = "1" if require_verifier_checks else "0"
    if model:
        env["XSGENT_MODEL"] = model
        env["XSGENT_BRANCH_MODEL"] = model
        env["XSGENT_EVAL_FIXED_MODEL"] = model
        # A same-model comparison must not silently spend on another configured
        # auxiliary model. Production configuration is never rewritten.
        for role in (
            "JUDGE", "TITLE", "SUGGEST", "COMPACTION", "WEB_DIGEST",
            "AUTO_REVIEW", "INSTRUCTIONS_CLEAN", "BRANCH_ROUTER",
        ):
            env[f"XSGENT_{role}_MODEL"] = model
    if reasoning_effort:
        env["XSGENT_REASONING_EFFORT"] = reasoning_effort
    if temperature is not None:
        env["XSGENT_TEMPERATURE"] = str(temperature)
    if seed is not None:
        env["XSGENT_SEED"] = str(seed)
    return env


def run_task(
    task: Task,
    *,
    attempt: int,
    model: str | None,
    permission: str,
    keep: bool,
    temperature: float | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    """在临时工作区里跑一次 xsgent，然后运行检查。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"xsgent-eval-{task.id}-"))
    try:
        workspace = tmp / "work"
        home = tmp / "home"  # 隔离评测会话，避免污染真实 ~/.xsgent/sessions
        home.mkdir(parents=True, exist_ok=True)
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
            f"{EVAL_WORKSPACE_SCOPE_NOTE}\n\n{task.prompt}",
        ]
        env = build_eval_subprocess_env(
            home,
            model=model,
            temperature=temperature,
            seed=seed,
        )
        record: dict[str, Any] = {
            "task": task.id,
            "attempt": attempt,
            "workspace": str(workspace),
            "difficulty": task.difficulty,
            "tags": list(task.tags),
        }
        if task.provenance is not None:
            record["provenance"] = task.provenance
        started = time.monotonic()
        payload: dict[str, Any] = {}
        try:
            proc = run_eval_process(
                command,
                cwd=workspace,
                env=env,
                timeout=task.timeout,
            )
            record["exit_code"] = proc.returncode
            try:
                payload = (
                    json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
                )
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict) or not payload:
                payload = {}
                record["error"] = (proc.stderr.strip() or "没有 JSON 输出")[-MAX_CHECK_OUTPUT:]
                record["outcome_unknown"] = True
            elif payload.get("is_error"):
                record["error"] = payload.get("error")
        except subprocess.TimeoutExpired:
            record["exit_code"] = None
            record["error"] = f"超时（{task.timeout}s）"
            record["outcome_unknown"] = True
        record["duration_s"] = round(time.monotonic() - started, 2)
        payload_tokens = _normalize_usage(payload.get("usage"))
        s_stats = session_stats(payload.get("session_id"), sessions_dir=home / "sessions")
        combined_tokens = s_stats.pop("combined_tokens", None)
        main_tokens = s_stats.pop("main_tokens", None)
        subagent_tokens = s_stats.pop("subagent_tokens", None)
        # 优先采用审计中的 combined（主 + 子代理，含 cached / reasoning）
        if isinstance(combined_tokens, dict) and combined_tokens.get("total_tokens", 0) > 0:
            tokens: dict[str, int] | None = combined_tokens
        elif payload_tokens is not None:
            tokens = payload_tokens
        else:
            tokens = None
        record["tokens"] = tokens
        record["main_tokens"] = main_tokens
        record["subagent_tokens"] = subagent_tokens
        record.update(s_stats)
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
            record.pop("workspace")
        return record
    finally:
        if not keep:
            shutil.rmtree(tmp)


# ---------------- 统计与汇总 ----------------


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def estimate_pass_at_k(n: int, c: int, k: int) -> float | None:
    """无偏组合估计 pass@k = 1 - C(n - c, k) / C(n, k)（含边界保护）。"""
    if n <= 0 or k <= 0:
        return None
    c_clamped = max(0, min(c, n))
    k_clamped = min(k, n)
    if c_clamped == 0:
        return 0.0
    if n - c_clamped < k_clamped:
        return 1.0
    return 1.0 - math.comb(n - c_clamped, k_clamped) / math.comb(n, k_clamped)


def estimate_pass_pow_k(n: int, c: int, k: int) -> float | None:
    """无偏组合估计 pass^k = C(c, k) / C(n, k)（无放回抽取 k 次全部通过的概率）。"""
    if n <= 0 or k <= 0:
        return None
    c_clamped = max(0, min(c, n))
    k_clamped = min(k, n)
    if c_clamped < k_clamped:
        return 0.0
    return math.comb(c_clamped, k_clamped) / math.comb(n, k_clamped)


def wilson_ci_95(wins: int, total: int, z: float = WILSON_Z_95) -> dict[str, float] | None:
    """二项比例的 Wilson 95% 置信区间；total<=0 返回 None。"""
    if total <= 0:
        return None
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return {
        "low": round(max(0.0, center - margin), 4),
        "high": round(min(1.0, center + margin), 4),
    }


def _extract_tok(record: dict[str, Any], key: str) -> float | None:
    toks = record.get("tokens")
    if not isinstance(toks, dict):
        return None
    val = toks.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool):
        return float(val)
    return None


def _summarize_group(
    records: list[dict[str, Any]],
    *,
    pass_at_k: float | None,
    pass_pow_k: float | None,
) -> dict[str, Any]:
    total = len(records)
    passed = sum(1 for r in records if r.get("passed"))
    tok_vals = [v for r in records if (v := _extract_tok(r, "total_tokens")) is not None]
    cached_vals = [v for r in records if (v := _extract_tok(r, "cached_tokens")) is not None]
    reasoning_vals = [v for r in records if (v := _extract_tok(r, "reasoning_tokens")) is not None]
    sub_vals = [
        float(r["subagent_tokens"])
        for r in records
        if isinstance(r.get("subagent_tokens"), int | float)
        and not isinstance(r.get("subagent_tokens"), bool)
    ]
    cost_vals = [
        float(r["cost_usd"])
        for r in records
        if isinstance(r.get("cost_usd"), int | float) and not isinstance(r.get("cost_usd"), bool)
    ]
    cost_complete_flags = [
        bool(r["cost_complete"]) for r in records if isinstance(r.get("cost_complete"), bool)
    ]
    return {
        "runs": total,
        "pass_rate": passed / total,
        "pass_rate_ci": wilson_ci_95(passed, total),
        "execution_ok_rate": (sum(1 for r in records if r.get("execution_ok", True)) / total),
        "pass_at_k": pass_at_k,
        "pass_pow_k": pass_pow_k,
        "tokens": _mean(tok_vals),
        # 全部尝试的费用除以成功交付数，包含失败成本；有用量缺失则结果未知。
        "tokens_per_success": sum(tok_vals) / passed if passed and len(tok_vals) == total else None,
        "cached_tokens": _mean(cached_vals),
        "reasoning_tokens": _mean(reasoning_vals),
        "subagent_tokens": _mean(sub_vals),
        "usage_coverage": len(tok_vals) / total,
        "cost": _mean(cost_vals),
        "cost_coverage": len(cost_vals) / total,
        "cost_complete_rate": (
            sum(1 for f in cost_complete_flags if f) / total if cost_complete_flags else None
        ),
        "turns": _mean([float(r["turns"]) for r in records if r.get("turns") is not None]),
        "tool_calls": _mean(
            [float(r["tool_calls"]) for r in records if r.get("tool_calls") is not None]
        ),
        "duration_s": _mean([float(r["duration_s"]) for r in records]),
        "active_s": _mean([float(r["active_s"]) for r in records if r.get("active_s") is not None]),
        "cache_hit_rate": _mean(
            [float(r["cache_hit_rate"]) for r in records if r.get("cache_hit_rate") is not None]
        ),
        "cmd_fail_rate": _mean(
            [float(r["cmd_fail_rate"]) for r in records if r.get("cmd_fail_rate") is not None]
        ),
        "tool_error_rate": _mean(
            [float(r["tool_error_rate"]) for r in records if r.get("tool_error_rate") is not None]
        ),
        "duplicate_read_rate": _mean(
            [
                float(r["duplicate_read_rate"])
                for r in records
                if isinstance(r.get("duplicate_read_rate"), int | float)
            ]
        ),
        "read_evidence_coverage": _mean(
            [
                float(r["read_evidence_coverage"])
                for r in records
                if isinstance(r.get("read_evidence_coverage"), int | float)
            ]
        ),
        "read_dedup_hit_rate": _mean(
            [
                float(r["read_dedup_hit_rate"])
                for r in records
                if isinstance(r.get("read_dedup_hit_rate"), int | float)
            ]
        ),
        "first_edit_success_rate": _mean(
            [
                float(r["first_edit_success_rate"])
                for r in records
                if isinstance(r.get("first_edit_success_rate"), int | float)
            ]
        ),
        "prefix_breaks": _mean(
            [float(r["prefix_breaks"]) for r in records if r.get("prefix_breaks") is not None]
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


def summarize(results: list[dict[str, Any]], *, k: int | None = None) -> dict[str, dict[str, Any]]:
    """按任务汇总：通过率（含 Wilson 95% CI）、无偏 pass@k/pass^k、全量 token/费用与遥测。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in results:
        groups.setdefault(str(record["task"]), []).append(record)
    summary: dict[str, dict[str, Any]] = {}
    for name, records in sorted(groups.items()):
        if not records:
            continue
        n = len(records)
        c = sum(1 for r in records if r.get("passed"))
        eff_k = min(k, n) if (k is not None and k > 0) else n
        summary[name] = _summarize_group(
            records,
            pass_at_k=estimate_pass_at_k(n, c, eff_k),
            pass_pow_k=estimate_pass_pow_k(n, c, eff_k),
        )
    if results:
        task_items = [summary[name] for name in sorted(groups) if name in summary]
        pat_vals = [
            float(item["pass_at_k"]) for item in task_items if item["pass_at_k"] is not None
        ]
        ppow_vals = [
            float(item["pass_pow_k"]) for item in task_items if item["pass_pow_k"] is not None
        ]
        summary["__all__"] = _summarize_group(
            results,
            pass_at_k=_mean(pat_vals),
            pass_pow_k=_mean(ppow_vals),
        )
    return summary


def _fmt(value: float | None, digits: int = 0) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}"


def format_table(summary: dict[str, dict[str, Any]]) -> str:
    has_repeat = any(item.get("runs", 0) > 1 for k, item in summary.items() if k != "__all__")
    has_cost = any(item.get("cost") is not None for item in summary.values())
    has_tps = any(item.get("tokens_per_success") is not None for item in summary.values())
    has_dup_read = any(item.get("duplicate_read_rate") is not None for item in summary.values())
    has_first_edit = any(
        item.get("first_edit_success_rate") is not None for item in summary.values()
    )
    header = f"{'任务':<32}{'次数':>6}{'通过率':>8}"
    if has_repeat:
        header += f"{'pass^k':>8}{'pass@k':>8}"
    header += f"{'token':>10}"
    if has_tps:
        header += f"{'token/成功':>12}"
    if has_cost:
        header += f"{'费用$':>9}"
    header += f"{'轮数':>7}{'工具':>7}"
    if has_dup_read:
        header += f"{'重复读':>8}{'读证据':>8}"
    if has_first_edit:
        header += f"{'首编成功':>9}"
    header += f"{'耗时s':>8}"
    rows = [header, "-" * len(header)]
    for name, item in summary.items():
        line = (
            f"{('合计' if name == '__all__' else name):<32}"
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
        if has_tps:
            line += f"{_fmt(item.get('tokens_per_success')):>12}"
        if has_cost:
            line += f"{_fmt(item.get('cost'), 4):>9}"
        line += f"{_fmt(item['turns'], 1):>7}{_fmt(item['tool_calls'], 1):>7}"
        if has_dup_read:
            dr = item.get("duplicate_read_rate")
            line += f"{(f'{dr * 100:.0f}%' if dr is not None else '-'):>8}"
            cov = item.get("read_evidence_coverage")
            line += f"{(f'{cov * 100:.0f}%' if cov is not None else '-'):>8}"
        if has_first_edit:
            fe = item.get("first_edit_success_rate")
            line += f"{(f'{fe * 100:.0f}%' if fe is not None else '-'):>9}"
        line += f"{_fmt(item['duration_s'], 1):>8}"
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


def _check_compare_warnings(
    old: dict[str, Any],
    new: dict[str, Any],
    old_summary: dict[str, dict[str, Any]],
    new_summary: dict[str, dict[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    old_tasks = {n for n in old_summary if n != "__all__"}
    new_tasks = {n for n in new_summary if n != "__all__"}
    if old_tasks != new_tasks:
        only_old = sorted(old_tasks - new_tasks)
        only_new = sorted(new_tasks - old_tasks)
        warnings.append(f"任务集不一致（仅旧：{only_old or '无'}；仅新：{only_new or '无'}）")
    if old.get("repeat") != new.get("repeat"):
        warnings.append(f"repeat 不一致：{old.get('repeat')!r} vs {new.get('repeat')!r}")
    if old.get("model") != new.get("model"):
        warnings.append(f"model 不一致：{old.get('model')!r} vs {new.get('model')!r}")
    raw_old_fp = old.get("harness_fingerprint")
    old_fp: dict[str, Any] = raw_old_fp if isinstance(raw_old_fp, dict) else {}
    raw_new_fp = new.get("harness_fingerprint")
    new_fp: dict[str, Any] = raw_new_fp if isinstance(raw_new_fp, dict) else {}
    if old_fp.get("harness_artifact_sha256") != new_fp.get("harness_artifact_sha256"):
        warnings.append("安装产物身份不一致，或源码与 wheel 混用")
    if old_fp.get("harness_dirty") or new_fp.get("harness_dirty"):
        warnings.append(
            "存在未提交脏工作区："
            f"dirty={old_fp.get('harness_dirty')!r}→{new_fp.get('harness_dirty')!r}"
        )
    if old.get("temperature") != new.get("temperature"):
        warnings.append(
            f"temperature 不一致：{old.get('temperature')!r} vs {new.get('temperature')!r}"
        )
    if old.get("seed") != new.get("seed"):
        warnings.append(f"seed 不一致：{old.get('seed')!r} vs {new.get('seed')!r}")
    old_cov = (old_summary.get("__all__") or {}).get("usage_coverage")
    new_cov = (new_summary.get("__all__") or {}).get("usage_coverage")
    if (
        isinstance(old_cov, int | float)
        and isinstance(new_cov, int | float)
        and abs(float(old_cov) - float(new_cov)) > 0.05
    ):
        warnings.append(f"usage_coverage 差异较大：{old_cov * 100:.0f}%→{new_cov * 100:.0f}%")
    return warnings


def compare(old_path: Path, new_path: Path) -> str:
    """对比两次结果文件，逐任务打印变化并附加可比性提醒。"""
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
    warnings = _check_compare_warnings(old, new, old_summary, new_summary)
    if warnings:
        rows.append("不可比提醒：")
        for w in warnings:
            rows.append(f"  - {w}")
    for name in [*names, "__all__"]:
        if name not in old_summary or name not in new_summary:
            continue
        a, b = old_summary[name], new_summary[name]
        extras: list[str] = []
        if has_repeat and (a.get("pass_pow_k") is not None or b.get("pass_pow_k") is not None):
            extras.append(f"pass^k {_delta(a.get('pass_pow_k'), b.get('pass_pow_k'), pct=True)}")
            extras.append(f"pass@k {_delta(a.get('pass_at_k'), b.get('pass_at_k'), pct=True)}")
        if a.get("tokens_per_success") is not None or b.get("tokens_per_success") is not None:
            extras.append(
                "token/成功 " + _delta(a.get("tokens_per_success"), b.get("tokens_per_success"))
            )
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
        if a.get("duplicate_read_rate") is not None or b.get("duplicate_read_rate") is not None:
            dup_delta = _delta(a.get("duplicate_read_rate"), b.get("duplicate_read_rate"), pct=True)
            extras.append(f"重复读 {dup_delta}")
            if (
                a.get("read_evidence_coverage") is not None
                or b.get("read_evidence_coverage") is not None
            ):
                extras.append(
                    "读证据 "
                    + _delta(
                        a.get("read_evidence_coverage"), b.get("read_evidence_coverage"), pct=True
                    )
                )
        if (
            a.get("first_edit_success_rate") is not None
            or b.get("first_edit_success_rate") is not None
        ):
            fe_delta = _delta(
                a.get("first_edit_success_rate"), b.get("first_edit_success_rate"), pct=True
            )
            extras.append(f"首编成功 {fe_delta}")
        if a.get("verify_coverage_rate") is not None or b.get("verify_coverage_rate") is not None:
            ver_delta = _delta(
                a.get("verify_coverage_rate"), b.get("verify_coverage_rate"), pct=True
            )
            extras.append(f"验证覆盖 {ver_delta}")
        if a.get("retry_count") is not None or b.get("retry_count") is not None:
            extras.append(f"重试 {_delta(a.get('retry_count'), b.get('retry_count'), 1)}")
        extra_str = (" | " + " | ".join(extras)) if extras else ""
        rows.append(
            f"{('合计' if name == '__all__' else name):<32}"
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
    if (EVALS_DIR / "bundle-files.json").is_file():
        return None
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


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _spent_totals(results: list[dict[str, Any]]) -> tuple[float, int]:
    spent_cost = sum(
        float(r["cost_usd"])
        for r in results
        if isinstance(r.get("cost_usd"), int | float) and not isinstance(r.get("cost_usd"), bool)
    )
    spent_tokens = sum(
        int(v) for r in results if (v := _extract_tok(r, "total_tokens")) is not None
    )
    return round(spent_cost, 6), spent_tokens


def _budget_usage_known(record: dict[str, Any], args: argparse.Namespace) -> bool:
    def valid(value: Any) -> bool:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    if args.max_tokens is not None and not valid(_extract_tok(record, "total_tokens")):
        return False
    return args.max_cost_usd is None or (
        valid(record.get("cost_usd")) and record.get("cost_complete") is True
    )


# ---------------- 命令行 ----------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xsgent 评测运行器")
    parser.add_argument("--filter", help="只跑 id 含这些子串的任务（逗号分隔）")
    parser.add_argument("--tag", help="只跑包含指定 tag 的任务（逗号分隔，任一命中）")
    parser.add_argument("--difficulty", help="只跑指定难度的任务（逗号分隔，如 easy,hard）")
    parser.add_argument("--repeat", type=int, default=1, help="每个任务重复次数")
    parser.add_argument("--model", help="使用的模型（通过 XSGENT_MODEL 传给 xsgent）")
    parser.add_argument("--temperature", type=float, help="采样温度（记录于报告并传给 xsgent）")
    parser.add_argument("--seed", type=int, help="随机种子（记录于报告并传给 xsgent）")
    parser.add_argument("--permission", default=DEFAULT_PERMISSION, help="xsgent 权限预设")
    parser.add_argument("--max-cost-usd", type=float, help="累计费用上限（USD），超限安全停止")
    parser.add_argument("--max-tokens", type=int, help="累计 token 上限，超限安全停止")
    parser.add_argument("--resume", type=Path, help="从已有结果文件断点续跑")
    parser.add_argument("--dry-run", action="store_true", help="不调用模型，只校验任务与检查脚本")
    parser.add_argument(
        "--strict-dry-run",
        action="store_true",
        help="严格 dry-run：缺少 requires 视为校验失败",
    )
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
        tasks = discover_tasks(args.filter, tags=args.tag, difficulty=args.difficulty)
    except TaskError as exc:
        print(f"任务文件错误：{exc}", file=sys.stderr)
        return 2
    if not tasks:
        print("没有匹配的任务", file=sys.stderr)
        return 2

    if args.dry_run or args.strict_dry_run:
        strict = bool(args.strict_dry_run)
        failed = skipped = drafts = 0
        for task in tasks:
            result = dry_run_task(task, strict=strict)
            if result.draft:
                drafts += 1
                print(f"草稿  {task.id}（待补全 to-eval 骨架）")
            elif result.skipped and result.ok:
                skipped += 1
                print(f"跳过  {task.id}（{result.skipped}）")
            elif result.ok:
                print(f"通过  {task.id}")
            else:
                failed += 1
                print(f"失败  {task.id}")
                for problem in result.problems:
                    print(f"      {problem}")
        print(f"\n{len(tasks)} 个任务，{skipped} 个跳过，{drafts} 个草稿，{failed} 个校验失败")
        return 1 if failed else 0

    if (
        args.repeat <= 0
        or any(
            value is not None and (not math.isfinite(value) or value < 0)
            for value in (args.max_cost_usd, args.max_tokens)
        )
        or (args.temperature is not None and not math.isfinite(args.temperature))
    ):
        print("重复次数、预算或温度无效", file=sys.stderr)
        return 2
    output = (
        args.output or args.resume or (RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}.json")
    ).resolve()
    if args.resume is not None and args.resume.resolve() != output:
        print("断点续跑必须继续原检查点，不能分叉费用账本", file=sys.stderr)
        return 2
    try:
        with _exclusive_checkpoint(output):
            return _run_live(args, tasks, output)
    except (OSError, ValueError) as exc:
        print(f"评测检查点拒绝执行：{exc}", file=sys.stderr)
        return 2


def _run_live(args: argparse.Namespace, tasks: list[Task], output: Path) -> int:
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    results: list[dict[str, Any]] = []
    done_keys: set[tuple[str, int]] = set()
    in_flight: dict[str, Any] | None = None
    fp = _read_harness_fingerprint()
    price_snapshot = _read_price_snapshot()
    effective_model = args.model or os.environ.get("XSGENT_MODEL")
    if effective_model is None:
        from xsgent.config import DEFAULT_MODEL

        effective_model = DEFAULT_MODEL
    fingerprint = _resume_fingerprint(tasks, args, fp, price_snapshot, effective_model)
    if args.resume is not None:
        if not output.is_file():
            raise ValueError("断点续跑文件不存在")
        prev = json.loads(output.read_text(encoding="utf-8"))
        if not isinstance(prev, dict) or prev.get("resume_fingerprint") != fingerprint:
            raise ValueError("断点续跑指纹不一致或旧报表缺少验证指纹；禁止混用样本")
        if "in_flight" not in prev or prev["in_flight"] is not None:
            raise ValueError("存在未结算/结果未知样本；须核实原运行，禁止自动重试或继续付费")
        prev_results = prev.get("results")
        if not isinstance(prev_results, list):
            raise ValueError("断点续跑样本列表非法")
        task_ids = {task.id for task in tasks}
        for rec in prev_results:
            if (
                not isinstance(rec, dict)
                or rec.get("task") not in task_ids
                or type(rec.get("attempt")) is not int
                or not 1 <= rec["attempt"] <= args.repeat
                or rec.get("outcome_unknown") is True
            ):
                raise ValueError("断点续跑包含越界或未结算样本")
            key = (rec["task"], rec["attempt"])
            if key in done_keys:
                raise ValueError("断点续跑包含重复样本")
            if not _budget_usage_known(rec, args):
                raise ValueError("断点续跑样本费用或用量未知；禁止继续预算运行")
            results.append(rec)
            done_keys.add(key)
        started_at = str(prev.get("started_at") or started_at)
        print(f"断点续跑：已加载 {len(results)} 条已完成样本", file=sys.stderr)
    elif output.exists():
        raise ValueError("结果文件已存在，请选择新路径或显式 --resume")

    task_meta = {
        t.id: {
            "title": t.title,
            "tags": list(t.tags),
            "difficulty": t.difficulty,
            "provenance": t.provenance,
        }
        for t in tasks
    }

    def _build_report(
        *, stopped_early: bool = False, stop_reason: str | None = None
    ) -> dict[str, Any]:
        spent_cost, spent_tokens = _spent_totals(results)
        return {
            "schema_version": SCHEMA_VERSION,
            "resume_fingerprint": fingerprint,
            "in_flight": in_flight,
            "started_at": started_at,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "model": effective_model,
            "temperature": args.temperature,
            "seed": args.seed,
            "git_commit": fp.get("harness_git_sha") or _git_commit(),
            "harness_fingerprint": fp,
            "price_snapshot": price_snapshot,
            "repeat": args.repeat,
            "task_meta": task_meta,
            "budget": {
                "max_cost_usd": args.max_cost_usd,
                "max_tokens": args.max_tokens,
                "spent_cost_usd": spent_cost,
                "spent_tokens": spent_tokens,
                "stopped_early": stopped_early,
                "stop_reason": stop_reason,
            },
            "results": results,
            "summary": summarize(results),
        }

    stopped_early = False
    stop_reason: str | None = None
    # A crash before the first attempt starts still leaves an auditable ledger.
    _atomic_write_json(output, _build_report())
    for task in tasks:
        if stopped_early:
            break
        missing = task.missing_requirements()
        if missing:
            print(f"跳过 {task.id}：缺少 {', '.join(missing)}", file=sys.stderr)
            continue
        for attempt in range(1, args.repeat + 1):
            if (task.id, attempt) in done_keys:
                print(f"续跑跳过 {task.id} #{attempt}", file=sys.stderr)
                continue
            spent_cost, spent_tokens = _spent_totals(results)
            if args.max_cost_usd is not None and spent_cost >= args.max_cost_usd:
                stopped_early = True
                stop_reason = (
                    f"达到费用预算上限（已花费 ${spent_cost:.6f} >= ${args.max_cost_usd:.6f}）"
                )
                print(f"预算停止：{stop_reason}", file=sys.stderr)
                break
            if args.max_tokens is not None and spent_tokens >= args.max_tokens:
                stopped_early = True
                stop_reason = f"达到 token 预算上限（已消耗 {spent_tokens} >= {args.max_tokens}）"
                print(f"预算停止：{stop_reason}", file=sys.stderr)
                break
            print(f"运行 {task.id} #{attempt} …", file=sys.stderr, flush=True)
            in_flight = {"task": task.id, "attempt": attempt, "state": "admitted"}
            # Persist admission before the first possibly paid operation.
            _atomic_write_json(output, _build_report())
            try:
                record = run_task(
                    task,
                    attempt=attempt,
                    model=effective_model,
                    permission=args.permission,
                    keep=args.keep,
                    temperature=args.temperature,
                    seed=args.seed,
                )
            except (Exception, KeyboardInterrupt) as exc:
                in_flight["state"] = "unknown"
                stopped_early = True
                stop_reason = f"样本未结算（{type(exc).__name__}）；请核实，不自动重试"
                _atomic_write_json(
                    output,
                    _build_report(
                        stopped_early=stopped_early,
                        stop_reason=stop_reason,
                    ),
                )
                break
            if record.get("task") != task.id or record.get("attempt") != attempt:
                in_flight["state"] = "unknown"
                stopped_early = True
                stop_reason = "样本身份不一致；须核实原操作，不自动重试或继续付费"
                _atomic_write_json(
                    output, _build_report(stopped_early=True, stop_reason=stop_reason)
                )
                break
            mark = "通过" if record["passed"] else "失败"
            print(
                f"  {mark}  token={_fmt_tokens(record.get('tokens'))} "
                f"轮数={record.get('turns')} 工具={record.get('tool_calls')} "
                f"耗时={record['duration_s']}s",
                file=sys.stderr,
            )
            results.append(record)
            if record.get("outcome_unknown") is True:
                in_flight["state"] = "unknown"
                stopped_early = True
                stop_reason = "样本结果未知；须核实原操作，不自动重试或继续付费"
                _atomic_write_json(
                    output,
                    _build_report(
                        stopped_early=True,
                        stop_reason=stop_reason,
                    ),
                )
                break
            done_keys.add((task.id, attempt))
            in_flight = None
            if not _budget_usage_known(record, args):
                stopped_early = True
                stop_reason = "本次样本费用或用量未知；预算任务安全停止"
                _atomic_write_json(
                    output,
                    _build_report(
                        stopped_early=True,
                        stop_reason=stop_reason,
                    ),
                )
                break
            _atomic_write_json(output, _build_report())

    report = _build_report(stopped_early=stopped_early, stop_reason=stop_reason)
    _atomic_write_json(output, report)
    print(format_table(report["summary"]))
    if stop_reason:
        print(f"\n提前停止：{stop_reason}")
    print(f"\n结果已写入 {output}")
    return 0 if (not stopped_early and results and all(r["passed"] for r in results)) else 1


if __name__ == "__main__":
    sys.exit(main())
