"""本机评测控制面：复用源码库的评测器，后台进程拥有结算与锁。"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xsgent import __version__
from xsgent.agent.evaluation_identity import (
    EvaluationIdentityError,
    installed_evaluation_dir,
    verify_installed_artifact,
)
from xsgent.agent.git_state import run_internal_git
from xsgent.agent.process_environment import build_launcher_env
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.app.audit.economics import effective_model_prices
from xsgent.app.audit.exporter import redact_audit_payload
from xsgent.config import ConfigError
from xsgent.paths import xsgent_home

E1_TASKS = (
    "py-fix-failing-test", "py-rename-function", "py-bug-from-log", "py-write-test",
    "cpp-multifile-refactor", "hard-large-output-triage", "hard-compaction-long-context",
    "hard-multifile-symbol-refactor", "hard-subagent-parallel-audit",
    "hard-permission-readonly-boundary",
)
PILOT_TASKS = ("py-fix-failing-test", "hard-subagent-parallel-audit")
CPP_TASKS = (
    "cpp-link-target", "cpp-raii-move-handle", "cpp-ring-wrap", "cpp-binary-frame",
    "cpp-config-crlf", "cpp-queue-close", "cpp-timestamp-wrap", "cpp-portable-path",
    "cpp-multifile-log-aggregate", "cpp-multifile-cache-revision",
)
CPP_PILOT_TASKS = ("cpp-config-crlf", "cpp-multifile-log-aggregate")
TRIAGE_TASKS = (
    "triage-service-bind", "triage-memory-pressure", "triage-storage-writeback",
    "triage-ssh-multiplex", "triage-route-policy", "triage-media-clock",
    "triage-stream-transport", "triage-upgrade-download", "triage-critical-path",
    "triage-async-recovery",
)
TRIAGE_PILOT_TASKS = ("triage-service-bind", "triage-critical-path")
EVALUATION_SUITES = {
    "e1": (E1_TASKS, PILOT_TASKS),
    "cpp": (CPP_TASKS, CPP_PILOT_TASKS),
    "triage": (TRIAGE_TASKS, TRIAGE_PILOT_TASKS),
}

def _suite_strategies(job: dict[str, Any]) -> tuple[str, str]:
    # 只读诊断不要求运行不存在的构建/测试；不降低代码题的独立验收门禁。
    return (
        ("single", "subagent_readonly") if _suite_name(job) == "triage"
        else ("single", "swarm_verified")
    )


ACTIVE = {"queued", "running", "pausing"}
RESUMABLE = {"operator_paused", "stop_after_settled_reached"}
ID_PATTERN = re.compile(r"[a-f0-9]{32}")


class EvaluationError(ValueError):
    """可安全展示的业务错误。"""


def _suite_name(job: dict[str, Any]) -> str:
    if job.get("mode") == "preflight":
        return "all"
    value = job.get("suite", "e1")
    return value if isinstance(value, str) and value in EVALUATION_SUITES else "unknown"


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write(path: Path, data: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".eval-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _source_repo() -> Path | None:
    root = Path(__file__).resolve().parents[3]
    if (root / ".git").exists() and (root / "evals" / "paired_benchmark.py").is_file():
        return root
    return None


def _source_sha(repo: Path, *, clean: bool) -> str:
    result = run_internal_git(repo, "rev-parse", "HEAD", timeout=5)
    sha = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"[a-f0-9]{40,64}", sha):
        raise EvaluationError("无法验证源码版本")
    if clean:
        status = run_internal_git(
            repo, "status", "--porcelain", "--untracked-files=all",
            "--", "src", "evals", "pyproject.toml", "uv.lock",
            timeout=10, disable_filters=True,
        )
        if status.returncode or status.stdout.strip():
            raise EvaluationError("真实评测要求干净的源码及任务集，请先提交本地改动")
    return sha


def _evaluation_assets() -> tuple[Path, Path | None]:
    repo = _source_repo()
    if repo is not None:
        return repo / "evals", repo
    bundled = installed_evaluation_dir()
    if bundled is None:
        raise EvaluationError("当前安装缺少可验证评测器，请更新完整安装包")
    return bundled, None


def _identity(*, clean: bool) -> dict[str, Any]:
    _, repo = _evaluation_assets()
    if repo is not None:
        return {"sha": _source_sha(repo, clean=clean), "artifact_sha256": None}
    try:
        return {"sha": None, "artifact_sha256": verify_installed_artifact()}
    except EvaluationIdentityError as exc:
        raise EvaluationError("当前安装产物校验失败，请重新安装可信版本") from exc


def _prices() -> list[dict[str, Any]]:
    # 与审计页单源对齐：合并本机 Magpie 快照与 config.toml [pricing]（用户覆盖优先）。
    try:
        return [
            price.model_dump()
            for _, price in sorted(effective_model_prices().items())
            if price.currency == "USD" and all(
                value is None or (math.isfinite(value) and value >= 0)
                for key, value in price.model_dump().items()
                if key.endswith("_per_million")
            )
        ]
    except ConfigError as exc:
        raise EvaluationError("模型定价配置不可用，请先修正模型设置") from exc


def _positive(payload: dict[str, Any], key: str, *, integer: bool = False) -> int | float:
    value = payload.get(key)
    if (
        not isinstance(value, (int, float)) or isinstance(value, bool)
        or (integer and type(value) is not int)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise EvaluationError("预算必须是有限正数，Token 上限必须为整数")
    return value


class EvaluationControl:
    """一个本机评测会话写者；默认脱离 Web 生命管道运行以支持前台无感重启。"""

    def __init__(self, home: Path | None = None, *, detach_workers: bool = True) -> None:
        self.home = (home or xsgent_home()).resolve()
        self.root = self.home / "evaluations"
        self.detach_workers = bool(detach_workers)
        self._children: dict[str, subprocess.Popen] = {}
        self._children_lock = threading.Lock()
        self._closing = False
        self._availability: tuple[bool, str, str] | None = None

    def _ensure(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _job_dir(self, job_id: str) -> Path:
        if not ID_PATTERN.fullmatch(job_id):
            raise EvaluationError("无效评测 ID")
        path = self.root / job_id
        if path.is_symlink() or not path.is_dir():
            raise EvaluationError("评测不存在")
        return path

    def _jobs(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        return sorted(
            (
                job for path in self.root.iterdir()
                if ID_PATTERN.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
                if (job := _read(path / "job.json")) and job.get("id") == path.name
            ),
            key=lambda job: job.get("created_at", 0), reverse=True,
        )

    def _reconcile_locked(self) -> bool:
        # 取不到 worker 锁，即使 HTTP 已断线也不能再派发。
        with hold_io_lock(self.root / ".worker.lock", exclusive=True, blocking=False) as free:
            if not free:
                return True
            busy = False
            for job in self._jobs():
                if job.get("status") not in ACTIVE:
                    continue
                if job.get("status") == "queued" and time.time() - job.get("queued_at", 0) < 60:
                    busy = True
                    continue
                # worker 已不在：未知扣费不可自动重跑，迟到 worker 必须重新核对 queued。
                job["status"] = "interrupted"
                job["reason"] = "worker_interrupted"
                _write(self._job_dir(job["id"]) / "job.json", job)
            return busy

    def is_busy(self) -> bool:
        if not self.root.is_dir():
            return False
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=False) as locked:
            return not locked or self._reconcile_locked()

    def _summary(
        self, job: dict[str, Any], *, ledger: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        path = self._job_dir(job["id"])
        if ledger is None:
            ledger = _read(path / "ledger.json")
        guard = ledger.get("budget_guard") or {}
        # 仅公开标量与内置任务名称，不公开原始输出、provider 地址、指纹或绝对路径。
        summary = {
            name: {key: row.get(key) for key in (
                "runs", "pass_rate", "cost_per_successful_task", "strategy_adherence_rate",
                "cost_coverage", "usage_coverage", "duration_p50_s", "tokens_mean",
            )}
            for name, row in (ledger.get("summary_by_strategy") or {}).items()
            if name in _suite_strategies(job) and isinstance(row, dict)
        }
        live = job.get("mode") == "live"
        if live:
            for name, row in summary.items():
                records = (ledger.get("results_by_strategy") or {}).get(name, [])
                if records:
                    row["cost_coverage"] = sum(
                        r.get("cost_complete") is True and r.get("cost_usd") is not None
                        for r in records
                    ) / len(records)
                    if row["cost_coverage"] != 1:
                        row["cost_per_successful_task"] = None
        if not live:
            for row in summary.values():
                row.update(cost_per_successful_task=None, cost_coverage=None)
        status = job.get("status")
        if status in ACTIVE and (path / "pause").exists():
            status = "pausing"
        completed = guard.get("completed_attempts", job.get("completed", 0))
        planned = guard.get("planned_attempts", job.get("planned", 0))
        known = guard.get("cost_samples_known", 0)
        # 运行中/不明结算不可把已知部分误写成最终账单。
        return {
            "id": job["id"], "mode": job.get("mode"), "phase": job.get("phase"),
            "suite": _suite_name(job),
            "status": status, "created_at": job.get("created_at"),
            "version": job.get("version") or ledger.get("xsgent_version"),
            "sha": job.get("sha"),
            "artifact_sha256": job.get("artifact_sha256"),
            "model": job.get("model"), "effort": job.get("effort"),
            "reason": job.get("reason") or guard.get("stop_reason"),
            "error": job.get("error"),
            "reviewed": bool(job.get("reviewed")),
            "completed": completed, "planned": planned,
            "current": guard.get("in_flight"),
            "known_cost_usd": guard.get("spent_cost_usd") if live and known else None,
            "known_tokens": (
                guard.get("spent_tokens") if live and guard.get("token_samples_known") else None
            ),
            "cost_samples_known": known if live else None,
            "token_samples_known": guard.get("token_samples_known") if live else None,
            "budget": job.get("budget"), "summary": summary,
            "checks": job.get("checks", []),
            "preflight_completed": job.get("preflight_completed"),
            "preflight_planned": job.get("preflight_planned"),
            "attempts": [
                {
                    "task": record.get("task"), "attempt": record.get("attempt"),
                    "strategy": name, "passed": record.get("passed"),
                    "duration_s": record.get("duration_s"),
                    "tokens": (
                        (record.get("tokens") or {}).get("total_tokens")
                        if live and record.get("usage_verified") is True else None
                    ),
                    "cost_usd": (
                        record.get("cost_usd") if live and record.get("cost_complete") is True
                        else None
                    ),
                }
                for name, records in (ledger.get("results_by_strategy") or {}).items()
                if name in _suite_strategies(job) for record in records
            ],
            "deletable": (
                status in {"complete", "failed", "paused", "interrupted"}
                and not (path / "ledger.json.lock").exists()
                and not (live and (
                    (status == "interrupted" or guard.get("in_flight")) and not job.get("reviewed")
                ))
            ),
            "resumable": status == "paused" and job.get("reason") in RESUMABLE
            and bool(guard) and not (path / "ledger.json.lock").exists()
            and not guard.get("in_flight") and completed < planned,
        }

    def snapshot(self) -> dict[str, Any]:
        if self._availability is None:
            try:
                _, repo = _evaluation_assets()
                if repo is None:
                    _identity(clean=False)
                self._availability = (True, "source" if repo is not None else "wheel", "")
            except EvaluationError as exc:
                self._availability = (False, "unavailable", str(exc))
        available, install_kind, unavailable_reason = self._availability
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=False) as locked:
            busy = not locked or self._reconcile_locked()
            if locked:
                self._cleanup_deleted_locked()
            jobs = []
            for job in self._jobs():
                # 源码同步或并发删除期间只读旧投影，禁止因查询等待长任务。
                with contextlib.suppress(EvaluationError):
                    jobs.append(self._summary(job))
        try:
            prices = _prices() if available else []
        except (ValueError, OSError):
            prices = []
        return {
            "available": available, "busy": busy, "prices": prices,
            "install_kind": install_kind, "unavailable_reason": unavailable_reason,
            "jobs": jobs,
        }

    def _launch(self, path: Path, job: dict[str, Any]) -> None:
        # 调用方持有准入锁；关闭与启动不能交错。
        if self._closing:
            raise EvaluationError("评测服务正在停止")
        assets, repo = _evaluation_assets()
        detached = self.detach_workers
        job.update(status="queued", reason=None, queued_at=time.time(), detached=detached)
        (path / "pause").unlink(missing_ok=True)
        _write(path / "job.json", job)
        # 真实调用使用本机模型设置；零费用模式严格剥离继承的凭据及配置。
        env = dict(os.environ) if job["mode"] == "live" else build_launcher_env()
        env["XSGENT_HOME"] = str(self.home)
        env.pop("XSGENT_EVAL_CMD", None)
        env.pop("XSGENT_PRICE_SNAPSHOT", None)
        for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP"):
            env.pop(key, None)
        env["PYTHONNOUSERSITE"] = "1"
        flags: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
            if sys.platform == "win32" else ({"start_new_session": True} if detached else {})
        )
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "xsgent.app.evaluation", job["id"]],
                cwd=repo if repo is not None else assets, env=env,
                stdin=subprocess.DEVNULL if detached else subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags,
            )
        except OSError as exc:
            job.update(status="failed", reason="worker_start_failed")
            _write(path / "job.json", job)
            raise EvaluationError("评测进程启动失败") from exc
        job["pid"] = proc.pid
        _write(path / "job.json", job)
        with self._children_lock:
            self._children[job["id"]] = proc

        def reap() -> None:
            proc.wait()
            if proc.stdin:
                proc.stdin.close()
            with self._children_lock:
                self._children.pop(job["id"], None)

        threading.Thread(target=reap, daemon=True, name="xsgent-eval-reaper").start()

    def close(self, *, pause_active: bool | None = None) -> None:
        """停机时默认保留 detached worker 运行；显式 ``pause_active=True`` 时暂停结算。"""
        self._closing = True
        should_pause = (not self.detach_workers) if pause_active is None else bool(pause_active)
        if not should_pause or not self.root.is_dir():
            return
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True):
            with self._children_lock:
                children = list(self._children.items())
            for job_id, proc in children:
                if proc.poll() is None:
                    (self._job_dir(job_id) / "pause").touch(mode=0o600, exist_ok=True)
        for _, proc in children:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                if proc.stdin:
                    proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    # 无法证明实际扣费：检查点 pending 保留，禁止自动续跑。
                    if sys.platform == "win32":
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                            check=False,
                        )
                    else:
                        proc.terminate()
                    proc.wait(timeout=5)
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True):
            for job_id, proc in children:
                if self._deleted_dir(job_id).is_dir():
                    continue
                path = self._job_dir(job_id)
                job = _read(path / "job.json")
                if proc.poll() is not None and job.get("status") in ACTIVE:
                    job.update(status="interrupted", reason="worker_interrupted")
                    _write(path / "job.json", job)

    def source_sync(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """源码同步与评测准入互斥，避免运行中的任务跨版本。"""
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked or self._reconcile_locked():
                raise EvaluationError("评测 Session 正在运行，请先暂停并等待结算")
            return fn(*args, **kwargs)

    def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = payload.get("mode")
        if mode not in ("preflight", "fake", "live"):
            raise EvaluationError("未知评测模式")
        requested_suite = payload.get("suite", "all" if mode == "preflight" else "e1")
        if not isinstance(requested_suite, str) or (
            requested_suite != "all" if mode == "preflight"
            else requested_suite not in EVALUATION_SUITES
        ):
            raise EvaluationError("未知评测题库")
        job_id = str(payload.get("id") or "")
        if not ID_PATTERN.fullmatch(job_id):
            raise EvaluationError("缺少有效操作 ID")
        job: dict[str, Any] = {
            "id": job_id, "mode": mode, "suite": requested_suite,
            "phase": "pilot" if mode == "live" else "full",
            "created_at": time.time(), "version": __version__,
            **_identity(clean=mode == "live"),
            "planned": 60 if mode != "preflight" else 0,
        }
        if mode == "live":
            if payload.get("acknowledge_cost") is not True:
                raise EvaluationError("真实评测可能消耗模型 API 余额或 Coding Plan 额度，请先确认")
            model = payload.get("model")
            price = next((p for p in _prices() if p["model"] == model), None)
            if not price or price != payload.get("price"):
                raise EvaluationError("模型缺少 USD 定价或定价已变化，请刷新确认")
            effort = payload.get("effort")
            if effort not in ("low", "medium", "high"):
                raise EvaluationError("请选择推理档位")
            total = _positive(payload, "total_usd")
            pilot = _positive(payload, "pilot_usd")
            attempt = _positive(payload, "attempt_usd")
            total_tokens = _positive(payload, "total_tokens", integer=True)
            pilot_tokens = _positive(payload, "pilot_tokens", integer=True)
            if not attempt <= pilot <= total or pilot_tokens > total_tokens:
                raise EvaluationError("单次、试点、完整评测预算层级不合法")
            job.update(model=model, effort=effort, price=price, budget={
                "total_usd": total, "pilot_usd": pilot, "attempt_usd": attempt,
                "total_tokens": total_tokens, "pilot_tokens": pilot_tokens,
            })
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked:
                raise EvaluationError("无法取得评测准入锁")
            path = self.root / job_id
            if self._deleted_dir(job_id).exists():
                raise EvaluationError("评测记录已删除，请新建评测")
            if path.exists():
                prior = _read(self._job_dir(job_id) / "job.json")
                if prior.get("mode") != mode or _suite_name(prior) != requested_suite:
                    raise EvaluationError("操作 ID 与原评测题库或模式不一致")
                return self._summary(prior)
            if self._reconcile_locked():
                raise EvaluationError("已有评测 Session 正在运行")
            if mode == "live" and any(
                other.get("mode") == "live" and other.get("status") == "interrupted"
                and not other.get("reviewed") for other in self._jobs()
            ):
                raise EvaluationError("存在未核对的中断真实评测，请先核对额度")
            path.mkdir(mode=0o700)
            self._launch(path, job)
        return self._summary(job)

    def pause(self, job_id: str) -> dict[str, Any]:
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked:
                raise EvaluationError("无法取得评测准入锁")
            path = self._job_dir(job_id)
            job = _read(path / "job.json")
            if job.get("status") in ACTIVE:
                (path / "pause").touch(mode=0o600, exist_ok=True)
            return self._summary(job)

    def review_interrupted(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("acknowledge_review") is not True:
            raise EvaluationError("请先核对实际额度和执行进程")
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked or self._reconcile_locked():
                raise EvaluationError("还有评测进程在运行")
            path = self._job_dir(job_id)
            job = _read(path / "job.json")
            if job.get("status") != "interrupted":
                raise EvaluationError("当前评测不需要人工核对")
            job["reviewed"] = True
            _write(path / "job.json", job)
            return self._summary(job)

    def resume(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked or self._reconcile_locked():
                raise EvaluationError("已有评测正在运行")
            path = self._job_dir(job_id)
            job = _read(path / "job.json")
            view = self._summary(job)
            if not view["resumable"]:
                raise EvaluationError("当前评测不能安全续跑，请核对检查点")
            if job["mode"] == "live":
                if _identity(clean=True) != {
                    "sha": job.get("sha"), "artifact_sha256": job.get("artifact_sha256"),
                }:
                    raise EvaluationError("安装产物或源码版本已变化，请新建评测")
                if any(
                    other.get("mode") == "live" and other.get("status") == "interrupted"
                    and not other.get("reviewed") for other in self._jobs()
                ):
                    raise EvaluationError("存在未核对的中断真实评测，请先核对额度")
                if payload.get("acknowledge_cost") is not True:
                    raise EvaluationError("继续真实评测前请确认额度消耗")
                if job["price"] not in _prices():
                    raise EvaluationError("模型定价已变化，不能续跑")
                if job["phase"] == "pilot" and view["completed"] >= 12:
                    if payload.get("continue_full") is not True:
                        raise EvaluationError("试点完成，请明确批准剩余 48 次")
                    job["phase"] = "full"
            job["resume"] = True
            self._launch(path, job)
            return self._summary(job)

    def export_job(self, job_id: str) -> tuple[str, dict[str, Any]]:
        """导出单条已停止评测的只读脱敏 JSON。"""
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked:
                raise EvaluationError("无法取得评测读取锁")
            path = self._job_dir(job_id)
            job = _read(path / "job.json")
            if not job or job.get("id") != job_id:
                raise EvaluationError("评测记录已损坏或不存在")
            if job.get("status") in ACTIVE:
                raise EvaluationError("评测仍在运行，请暂停或等待结算后导出")
            ledger = _read(path / "ledger.json")
            summary = self._summary(job, ledger=ledger)
        created_ts = job.get("created_at")
        stamp = "unknown"
        if isinstance(created_ts, (int, float)) and math.isfinite(created_ts):
            with contextlib.suppress(ValueError, OSError, OverflowError):
                stamp = datetime.fromtimestamp(created_ts, tz=UTC).strftime("%Y%m%d-%H%M%S")
        version = str(summary.get("version") or "unknown")
        safe_ver = (
            version if re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version)
            else "unknown"
        )
        raw_mode = summary.get("mode")
        mode = raw_mode if raw_mode in ("preflight", "fake", "live") else "eval"
        filename = f"xsgent-eval-{mode}-v{safe_ver.removeprefix('v')}-{stamp}-{job_id[:8]}.json"
        # 不把内部 ledger 子树直接拷出；版本、任务、策略与已知计量用公开投影，
        # 只额外保留用于复现实验的非敏感数值，避免命令、日志、路径及 provider 配置。
        guard = ledger.get("budget_guard") or {}
        price = job.get("price") if mode == "live" else None
        fingerprint = ledger.get("fingerprint") or {}
        price_fields = (
            "input_per_million", "output_per_million", "cached_input_per_million",
            "cache_write_per_million", "cache_write_5m_per_million", "cache_write_1h_per_million",
        )
        payload: dict[str, Any] = {
            "schema_version": 1,
            "exported_at": datetime.now(UTC).isoformat(),
            "job": summary,
            "ledger_meta": {
                "repeat": (
                    fingerprint.get("repeat") if type(fingerprint.get("repeat")) is int else None
                ),
                "seed": ledger.get("seed") if type(ledger.get("seed")) is int else None,
                "baseline": (
                    ledger.get("baseline") if ledger.get("baseline") in _suite_strategies(job)
                    else None
                ),
                "budget_guard": {
                    key: guard.get(key) for key in (
                        "completed_attempts", "planned_attempts", "cost_samples_known",
                        "token_samples_known", "stopped_early",
                    ) if type(guard.get(key)) in (int, bool)
                },
                "experiment": {
                    key: fingerprint.get(key) for key in (
                        "task_set_hash", "prompt_hash", "tools_hash", "order_hash",
                        "evaluator_source_hash",
                    ) if isinstance(fingerprint.get(key), str)
                    and re.fullmatch(r"[a-f0-9]{8,64}", fingerprint[key])
                },
                "price_usd_per_million": {
                    key: price.get(key) for key in price_fields
                    if type(price.get(key)) in (int, float) and math.isfinite(price[key])
                } if isinstance(price, dict) and price.get("currency") == "USD" else None,
            },
        }
        if ledger.get("results_by_strategy"):
            from xsgent.app.audit.profiling import (
                build_sanitized_evidence_pack,
                find_evidence_pack_leaks,
            )

            allowed_tasks = EVALUATION_SUITES.get(_suite_name(job), ((), ()))[0]
            evidence = build_sanitized_evidence_pack(ledger, allowed_task_ids=allowed_tasks)
            if find_evidence_pack_leaks(evidence):
                raise EvaluationError("评测证据包脱敏校验失败，已拒绝导出")
            payload["evidence"] = evidence
        cleaned, _ = redact_audit_payload(payload, profile="strict")
        return filename, cleaned

    def _deleted_dir(self, job_id: str) -> Path:
        return self.root / (".deleted-" + job_id)

    def _cleanup_deleted_locked(self) -> None:
        """已原子移出活动命名空间的目录只保留空墓碑，异常/重启后继续清理。"""
        for path in self.root.glob(".deleted-*"):
            if not ID_PATTERN.fullmatch(path.name.removeprefix(".deleted-")):
                continue
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                children = list(path.iterdir())
            except OSError:
                continue
            for child in children:
                try:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink(missing_ok=True)
                except OSError:
                    # 下次读取时继续，绝不让已删除记录重新参与调度。
                    continue

    @staticmethod
    def _cleanup_pending(tomb: Path) -> bool:
        try:
            return any(tomb.iterdir())
        except OSError:
            return True

    def delete(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """显式确认后原子移除已停止记录；不允许绕过未知扣费核对。"""
        if payload.get("acknowledge_delete") is not True:
            raise EvaluationError("请先确认永久删除评测记录")
        if not ID_PATTERN.fullmatch(job_id):
            raise EvaluationError("无效评测 ID")
        self._ensure()
        with hold_io_lock(self.root / ".admission.lock", exclusive=True, blocking=True) as locked:
            if not locked or self._closing or self._reconcile_locked():
                raise EvaluationError("评测进程正在运行，请等待结算后再删除")
            tomb = self._deleted_dir(job_id)
            if tomb.is_dir() and not tomb.is_symlink():
                self._cleanup_deleted_locked()
                return {"deleted": job_id, "cleanup_pending": self._cleanup_pending(tomb)}
            path = self._job_dir(job_id)
            job = _read(path / "job.json")
            if job.get("id") != job_id or not self._summary(job)["deletable"]:
                raise EvaluationError("评测未安全结算或尚未核对真实扣费，不能删除")
            # 同一文件系统内原子移动后，旧操作 ID 永不重新准入。
            path.rename(tomb)
            self._cleanup_deleted_locked()
            return {"deleted": job_id, "cleanup_pending": self._cleanup_pending(tomb)}


def _load_paired(assets: Path) -> Any:
    name = "xsgent_web_paired_benchmark"
    spec = importlib.util.spec_from_file_location(name, assets / "paired_benchmark.py")
    if spec is None or spec.loader is None:
        raise EvaluationError("评测器不可用")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _execute(path: Path, job: dict[str, Any]) -> None:
    assets, _ = _evaluation_assets()
    identity = _identity(clean=job["mode"] == "live")
    if identity != {"sha": job.get("sha"), "artifact_sha256": job.get("artifact_sha256")}:
        raise EvaluationError("源码或安装产物身份已变化")
    if job["mode"] == "live" and job["price"] not in _prices():
        raise EvaluationError("模型定价已变化")
    paired = _load_paired(assets)
    runner = paired._load_eval_runner()
    pause = (path / "pause").exists
    if job["mode"] == "preflight":
        tasks = runner.discover_tasks()
        job.update(planned=len(tasks), completed=0, checks=[])
        _write(path / "job.json", job)
        for task in tasks:
            if pause():
                job.update(status="paused", reason="preflight_paused")
                return
            result = runner.dry_run_task(task, strict=True)
            state = "draft" if result.draft else "passed" if result.ok else "failed"
            job["checks"].append({
                "task": task.id, "status": state, "missing": list(task.missing_requirements()),
            })
            job["completed"] += 1
            _write(path / "job.json", job)
        job.update(
            status="complete" if all(r["status"] == "passed" for r in job["checks"]) else "failed",
            reason="preflight_finished",
        )
        return
    suite = EVALUATION_SUITES.get(_suite_name(job))
    if suite is None:
        raise EvaluationError("未知评测题库")
    task_ids, pilot_ids = suite
    tasks = [task for task in runner.discover_tasks() if task.id in task_ids]
    if {task.id for task in tasks} != set(task_ids):
        raise EvaluationError("评测任务集不完整")
    options: dict[str, Any] = {}
    live = job["mode"] == "live"
    if live:
        budget = job["budget"]
        options.update(
            model=job["model"], reasoning_effort=job["effort"], expected_price=job["price"],
            max_cost_usd=budget["total_usd"], max_tokens=budget["total_tokens"],
            per_attempt_budget_usd=budget["attempt_usd"],
        )
        if job["phase"] == "pilot":
            options.update(
                stop_after_settled=12, stage_max_cost_usd=budget["pilot_usd"],
                stage_max_tokens=budget["pilot_tokens"],
            )
        # 真实试点前严格校验固定任务；缺依赖或草稿就停，不发请求。
        if not job.get("resume"):
            job.update(preflight_completed=0, preflight_planned=len(tasks), checks=[])
            _write(path / "job.json", job)
            for task in tasks:
                if pause():
                    job.update(status="paused", reason="preflight_paused")
                    return
                result = runner.dry_run_task(task, strict=True)
                job["checks"].append({
                    "task": task.id, "status": "passed" if result.ok and not result.draft
                    and not result.skipped else "failed",
                    "missing": list(task.missing_requirements()),
                })
                if not result.ok or result.draft or result.skipped:
                    job.update(status="failed", reason="preflight_failed")
                    return
                job["preflight_completed"] += 1
                _write(path / "job.json", job)
    ledger = path / "ledger.json"
    report = paired.run_benchmark(
        tasks, strategies=list(_suite_strategies(job)), baseline="single", repeat=3,
        permission="read-only" if _suite_name(job) == "triage" else "workspace-write",
        seed=42, pilot_tasks=pilot_ids, fake=not live, checkpoint_path=ledger,
        resume_path=ledger if job.get("resume") else None, stop_requested=pause, **options,
    )
    guard = report["budget_guard"]
    reason = guard.get("stop_reason")
    if guard.get("in_flight"):
        job.update(status="interrupted", reason=reason or "unknown_outcome")
    elif guard["completed_attempts"] == guard["planned_attempts"] and not reason:
        job.update(status="complete", reason=None)
    else:
        job.update(status="paused", reason=reason)


def _worker(job_id: str) -> None:
    control = EvaluationControl()
    path = control._job_dir(job_id)
    # 所有准入、重启修复与 worker 启动使用相同锁顺序。
    with contextlib.ExitStack() as stack:
        with hold_io_lock(
            control.root / ".admission.lock", exclusive=True, blocking=True
        ) as admitted:
            if not admitted:
                return
            job = _read(path / "job.json")
            if job.get("status") != "queued":
                return
            if not stack.enter_context(
                hold_io_lock(control.root / ".worker.lock", exclusive=True, blocking=False)
            ):
                job.update(status="failed", reason="worker_conflict")
                _write(path / "job.json", job)
                return
            job.update(status="running")
            _write(path / "job.json", job)
        worker_done = threading.Event()

        if not job.get("detached"):
            def watch_parent() -> None:
                # 非脱离模式：stdin 是 Web 持有的生命管道；浏览器断线不关闭它。
                # Web 退出、崩溃或关闭管道时，禁止派发新尝试并中断当前等待。
                if os.read(sys.stdin.fileno(), 1) == b"" and not worker_done.is_set():
                    (path / "pause").touch(mode=0o600, exist_ok=True)
                    if sys.platform == "win32":
                        signal.raise_signal(signal.SIGINT)
                    else:
                        os.kill(os.getpid(), signal.SIGINT)

            threading.Thread(target=watch_parent, daemon=True, name="xsgent-eval-parent").start()
        try:
            if job["mode"] == "live":
                _execute(path, job)
            else:
                # 假评测/检查器不可读取用户模型配置。
                with tempfile.TemporaryDirectory(prefix="xsgent-eval-free-") as free_home:
                    os.environ["XSGENT_HOME"] = free_home
                    _execute(path, job)
        except (
            KeyboardInterrupt, OSError, ValueError, RuntimeError, subprocess.SubprocessError,
        ) as exc:
            pending = (_read(path / "ledger.json").get("budget_guard") or {}).get("in_flight")
            job.update(
                status="interrupted" if pending else "failed",
                reason="worker_interrupted" if pending else "worker_failed",
            )
            if isinstance(exc, ValueError) and str(exc).strip():
                # 仅透出校验/隔离提示，截断长度避免把底层长堆栈或大段内容写入元数据。
                job["error"] = " ".join(str(exc).split())[:200]
        finally:
            worker_done.set()
            _write(path / "job.json", job)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(2)
    _worker(sys.argv[1])
