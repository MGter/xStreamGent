"""定时任务调度核心：支持 5 字段 cron、固定间隔（interval）与单次定时（once）。

位于 L1 ``xsgent.agent`` 层，仅依赖标准库、pydantic 与 L0（``config``、``logs``）：
- 模型定义、cron 解析、校验规范化与人类可读格式化；
- 跨线程/跨进程文件锁 + 原子写入 + 文件签名，供 Agent 工具、CLI、TUI 与 Web Hub 共用；
- Agent 内置 ``schedule`` 工具的 schema、参数校验与动作执行。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from xsgent.config import normalize_model_name, normalize_reasoning_effort, xsgent_home
from xsgent.logs import get_logger

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

_log = get_logger("scheduler")

ScheduleKind = Literal["cron", "interval", "once"]
ScheduleSessionMode = Literal["reuse", "new", "session"]
ScheduleStatus = Literal["ok", "failed", "running", "queued", "skipped", "interrupted"]
ScheduleAction = Literal["list", "create", "update", "enable", "disable", "delete"]
ScheduleFileSignature = tuple[int, int, int, str] | None

SCHEDULE_TOOL_NAME = "schedule"
DEFAULT_INTERVAL_SECONDS = 3600
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 30 * 86400
MAX_ONCE_DELAY_SECONDS = 366 * 86400 * 5
MAX_SCHEDULE_NAME_CHARS = 80
MAX_SCHEDULE_PROMPT_CHARS = 16_000
MAX_SCHEDULES = 100
_MAX_HASH_BYTES = 2_000_000

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_CRON_PART_RE = re.compile(r"^(\*|\d+|\d+-\d+)(?:/(\d+))?$")
_PROCESS_LOCK = threading.Lock()


@dataclass(frozen=True)
class CronSpec:
    """解析后的 5 字段 cron 表达式（分 时 日 月 周）。"""

    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0=周日 … 6=周六（与 cron 一致）
    dom_wildcard: bool
    dow_wildcard: bool

    def matches(self, dt: datetime) -> bool:
        if (
            dt.month not in self.months
            or dt.hour not in self.hours
            or dt.minute not in self.minutes
        ):
            return False
        # 标准 cron：Python weekday() 为 0=周一..6=周日，转换到 0=周日..6=周六
        cron_dow = (dt.weekday() + 1) % 7
        dom_hit = dt.day in self.days
        dow_hit = cron_dow in self.weekdays
        if self.dom_wildcard and self.dow_wildcard:
            return True
        if self.dom_wildcard:
            return dow_hit
        if self.dow_wildcard:
            return dom_hit
        # 日和周都有限制时按标准 cron 取 OR
        return dom_hit or dow_hit


def _parse_cron_field(
    raw: str, low: int, high: int, *, sunday_is_seven: bool = False
) -> tuple[frozenset[int], bool]:
    text = raw.strip()
    if not text:
        raise ValueError("cron 字段不能为空")
    is_wildcard = text == "*"
    values: set[int] = set()
    for part in text.split(","):
        match = _CRON_PART_RE.match(part.strip())
        if not match:
            raise ValueError(f"cron 字段格式不合法：{raw!r}")
        base, step_raw = match.group(1), match.group(2)
        step = int(step_raw) if step_raw is not None else 1
        if step <= 0:
            raise ValueError(f"cron 步长必须大于 0：{raw!r}")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            s_raw, e_raw = base.split("-", 1)
            start, end = int(s_raw), int(e_raw)
            if start > end:
                raise ValueError(f"cron 范围起始不能大于结束：{raw!r}")
        else:
            start = int(base)
            # "5/15" 语义：从 5 开始到字段上限每隔 15 一次
            end = high if step_raw is not None else start
        effective_high = high + 1 if sunday_is_seven else high
        if start < low or end > effective_high:
            raise ValueError(f"cron 数值越界（应在 {low}-{effective_high}）：{raw!r}")
        for val in range(start, end + 1, step):
            values.add(0 if (sunday_is_seven and val == 7) else val)
    if not values:
        raise ValueError(f"cron 字段没有匹配值：{raw!r}")
    return frozenset(values), is_wildcard


def parse_cron(expr: str) -> CronSpec:
    """解析标准 5 字段 cron 表达式：``分 时 日 月 周``。"""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError("cron 表达式需要 5 个字段：分 时 日 月 周（例如 */30 * * * *）")
    minutes, _ = _parse_cron_field(parts[0], 0, 59)
    hours, _ = _parse_cron_field(parts[1], 0, 23)
    days, dom_wild = _parse_cron_field(parts[2], 1, 31)
    months, _ = _parse_cron_field(parts[3], 1, 12)
    weekdays, dow_wild = _parse_cron_field(parts[4], 0, 6, sunday_is_seven=True)
    return CronSpec(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
    )


def next_cron_time(expr: str, after: float | datetime) -> datetime:
    """计算严格晚于 ``after`` 的下一次触发本地时间（精确到分钟）。"""
    spec = parse_cron(expr)
    if isinstance(after, datetime):
        base = after.astimezone()
    else:
        base = datetime.fromtimestamp(after).astimezone()
    # 向下取整到分钟再加 1 分钟，确保严格晚于 after
    candidate = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # 最多向后扫描 4 年（含闰年）
    deadline = candidate + timedelta(days=366 * 4)
    while candidate < deadline:
        if candidate.month not in spec.months:
            if candidate.month == 12:
                candidate = candidate.replace(
                    year=candidate.year + 1, month=1, day=1, hour=0, minute=0
                )
            else:
                candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
            continue
        cron_dow = (candidate.weekday() + 1) % 7
        dom_hit = candidate.day in spec.days
        dow_hit = cron_dow in spec.weekdays
        day_ok = (
            True
            if (spec.dom_wildcard and spec.dow_wildcard)
            else dow_hit
            if spec.dom_wildcard
            else dom_hit
            if spec.dow_wildcard
            else (dom_hit or dow_hit)
        )
        if not day_ok:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if candidate.hour not in spec.hours:
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue
        if candidate.minute in spec.minutes:
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError(f"cron 表达式在 4 年内没有可用触发时间：{expr!r}")


def parse_run_at(raw: str) -> datetime:
    """解析单次定时时间（支持 ISO 8601 或 ``YYYY-MM-DD HH:MM``，无时区时按本地时区）。"""
    text = raw.strip()
    if not text:
        raise ValueError("单次定时时间不能为空")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"时间格式不合法（请用 YYYY-MM-DDTHH:MM 或 ISO 时间）：{raw!r}") from exc
    return dt.astimezone()


def _parse_delay_seconds(raw: object) -> int:
    if isinstance(raw, bool | float) or raw is None:
        raise ValueError("delay_seconds 必须是正整数")
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError("delay_seconds 必须是正整数") from exc
    if value <= 0:
        raise ValueError("delay_seconds 必须大于 0")
    if value > MAX_ONCE_DELAY_SECONDS:
        raise ValueError(f"delay_seconds 不能超过 {MAX_ONCE_DELAY_SECONDS} 秒")
    return value


class ScheduleTask(BaseModel):
    """一条定时任务定义与最近一次运行状态。"""

    id: str = Field(default_factory=lambda: f"sch_{uuid.uuid4().hex[:8]}")
    name: str
    prompt: str
    kind: ScheduleKind = "cron"
    expr: str = "0 9 * * *"  # cron 模式使用
    interval_seconds: int | None = None  # interval 模式使用
    run_at: str | None = None  # once 模式使用（ISO 时间字符串）
    workspace: str = ""  # 为空时使用服务启动目录
    session_mode: ScheduleSessionMode = "reuse"  # reuse=专属复用 / session=指定会话 / new=每次新建
    session_id: str | None = None  # session 或 reuse 绑定后的目标会话 ID
    model: str | None = None
    reasoning_effort: str | None = None
    max_turns: int | None = None
    max_budget_usd: float | None = None
    enabled: bool = True
    created_at: float = Field(default_factory=time.time)
    last_run_at: float | None = None
    last_status: ScheduleStatus | None = None
    last_error: str | None = None
    last_session_id: str | None = None
    next_run_at: float | None = None


def schedules_path() -> Path:
    return xsgent_home() / "schedules.json"


def _signature_for_path(path: Path, raw: bytes | None = None) -> ScheduleFileSignature:
    try:
        st = path.stat()
    except OSError:
        return None
    if raw is not None:
        digest = (
            hashlib.blake2b(raw, digest_size=16).hexdigest() if len(raw) <= _MAX_HASH_BYTES else ""
        )
        return (st.st_mtime_ns, st.st_size, st.st_ino, digest)
    if st.st_size > _MAX_HASH_BYTES:
        return (st.st_mtime_ns, st.st_size, st.st_ino, "")
    try:
        data = path.read_bytes()
    except OSError:
        return None
    digest = hashlib.blake2b(data, digest_size=16).hexdigest()
    return (st.st_mtime_ns, st.st_size, st.st_ino, digest)


def schedules_file_signature(path: Path | None = None) -> ScheduleFileSignature:
    """返回 ``schedules.json`` 的文件签名；文件不存在或不可读时返回 ``None``。"""
    return _signature_for_path(path or schedules_path())


def _flock_acquire(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(0.01)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _flock_release(fd: int) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def schedules_lock(path: Path | None = None) -> Iterator[None]:
    """跨线程与跨进程排他锁，保护 ``schedules.json`` 的读-改-写。"""
    target = path or schedules_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _PROCESS_LOCK:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _flock_acquire(fd)
            yield
        finally:
            _flock_release(fd)
            os.close(fd)


@contextlib.contextmanager
def schedule_run_lock(task_id: str, path: Path | None = None) -> Iterator[bool]:
    """单任务运行租约；进程退出由 OS 释放，锁文件本身不能删除或重建。"""
    from xsgent.agent.storage.locks import hold_io_lock

    target = path or schedules_path()
    name = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    lock_path = target.parent / ".schedule-runs" / f"{name}.lock"
    with hold_io_lock(lock_path, exclusive=True, blocking=False) as locked:
        yield locked


def recover_interrupted_schedules(
    path: Path | None = None,
) -> tuple[list[ScheduleTask], ScheduleFileSignature]:
    """恢复没有存活运行租约的旧 running/queued 记录，不重放可能有副作用的任务。"""
    target = path or schedules_path()
    with schedules_lock(target):
        tasks, signature, valid = read_schedules_snapshot(target)
        if not valid:
            raise ValueError("schedules.json 内容损坏，不能恢复定时状态")
        changed = False
        for index, task in enumerate(tasks):
            if task.last_status not in ("running", "queued"):
                continue
            with schedule_run_lock(task.id, target) as locked:
                if not locked:
                    continue
                tasks[index] = task.model_copy(
                    update={
                        "last_status": "interrupted",
                        "last_error": "上次服务退出，执行结果未知；未自动重试",
                    }
                )
                changed = True
        if changed:
            signature = _save_unlocked(tasks, target)
        return tasks, signature


def _atomic_write(path: Path, payload: object) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(raw)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        return raw
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def compute_next_run(task: ScheduleTask, now: float | None = None) -> float | None:
    """按任务类型计算下一次触发的 Unix 时间戳；停用或已过期的 once 返回 None。"""
    if not task.enabled:
        return None
    ts = time.time() if now is None else now
    if task.kind == "cron":
        return next_cron_time(task.expr, ts).timestamp()
    if task.kind == "interval":
        interval = task.interval_seconds or DEFAULT_INTERVAL_SECONDS
        return ts + interval
    if task.kind == "once":
        if not task.run_at:
            return None
        target = parse_run_at(task.run_at).timestamp()
        return target if target > ts else None
    raise ValueError(f"不支持的定时类型：{task.kind}")


def normalize_task(raw: dict[str, object], *, existing: ScheduleTask | None = None) -> ScheduleTask:
    """校验并规范化来自接口、CLI 或 Agent 工具的定时任务参数。"""
    raw_id = raw.get("id")
    if existing is not None:
        task_id = existing.id
    elif isinstance(raw_id, str) and raw_id.strip():
        task_id = raw_id.strip()
    else:
        task_id = f"sch_{uuid.uuid4().hex[:8]}"
    if not _ID_PATTERN.match(task_id):
        raise ValueError(f"任务 ID 不合法：{task_id!r}")
    name = str(raw.get("name", "")).strip()
    if not name:
        raise ValueError("任务名称不能为空")
    if len(name) > MAX_SCHEDULE_NAME_CHARS:
        raise ValueError(f"任务名称不能超过 {MAX_SCHEDULE_NAME_CHARS} 个字符")
    prompt = str(raw.get("prompt", "")).strip()
    if not prompt:
        raise ValueError("任务提示词不能为空")
    if len(prompt) > MAX_SCHEDULE_PROMPT_CHARS:
        raise ValueError(f"任务提示词不能超过 {MAX_SCHEDULE_PROMPT_CHARS} 个字符")

    kind_raw = str(raw.get("kind", "cron")).strip().lower()
    if kind_raw not in ("cron", "interval", "once"):
        raise ValueError(f"定时类型只能是 cron / interval / once，收到：{kind_raw}")
    kind: ScheduleKind = kind_raw  # type: ignore[assignment]

    expr = str(raw.get("expr", "")).strip()
    interval_seconds: int | None = None
    run_at: str | None = None
    if kind == "cron":
        parse_cron(expr)
    elif kind == "interval":
        iv_raw = raw.get("interval_seconds", raw.get("intervalSeconds", DEFAULT_INTERVAL_SECONDS))
        if isinstance(iv_raw, bool) or iv_raw is None:
            raise ValueError("间隔秒数必须是正整数")
        try:
            interval_seconds = int(str(iv_raw))
        except ValueError as exc:
            raise ValueError("间隔秒数必须是正整数") from exc
        if not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS:
            raise ValueError(
                f"间隔时间必须在 {MIN_INTERVAL_SECONDS} 秒到 {MAX_INTERVAL_SECONDS} 秒之间"
            )
    else:
        delay_raw = raw.get("delay_seconds", raw.get("delaySeconds"))
        has_delay = delay_raw is not None and str(delay_raw).strip() != ""
        at_raw_obj = raw.get("run_at", raw.get("runAt"))
        at_raw = "" if at_raw_obj is None else str(at_raw_obj).strip()
        has_at = bool(at_raw)
        if has_delay and has_at:
            raise ValueError("单次定时不能同时指定 run_at 和 delay_seconds")
        if has_delay:
            delay_seconds = _parse_delay_seconds(delay_raw)
            base = datetime.now().astimezone()
            # 有微秒时向上取整到整秒，确保目标时间严格不早于 base + delay_seconds
            extra = 1 if base.microsecond > 0 else 0
            target_dt = base.replace(microsecond=0) + timedelta(seconds=delay_seconds + extra)
            run_at = target_dt.isoformat(timespec="seconds")
        else:
            parsed_dt = parse_run_at(at_raw)
            timespec = "seconds" if parsed_dt.second != 0 else "minutes"
            run_at = parsed_dt.isoformat(timespec=timespec)

    model_raw = raw.get("model")
    model = (
        normalize_model_name(str(model_raw), "model")
        if model_raw is not None and str(model_raw).strip()
        else None
    )
    effort_raw = raw.get("reasoning_effort", raw.get("reasoningEffort"))
    effort = normalize_reasoning_effort(effort_raw) if effort_raw is not None else None

    workspace = str(raw.get("workspace", "")).strip()
    session_raw = raw.get("session_id", raw.get("sessionId"))
    session_id = (
        str(session_raw).strip() if session_raw is not None and str(session_raw).strip() else None
    )
    mode_raw = raw.get("session_mode", raw.get("sessionMode"))
    if mode_raw is not None and str(mode_raw).strip():
        mode_str = str(mode_raw).strip().lower()
        if mode_str not in ("reuse", "new", "session"):
            raise ValueError(f"会话模式只能是 reuse / new / session，收到：{mode_str}")
        session_mode: ScheduleSessionMode = mode_str  # type: ignore[assignment]
    elif session_id:
        session_mode = "session"
    elif existing is not None:
        session_mode = existing.session_mode
    else:
        session_mode = "reuse"
    if session_mode == "new":
        session_id = None
    elif session_mode == "session" and not session_id:
        raise ValueError("session 模式必须指定目标 session_id")
    enabled = bool(raw.get("enabled", True))

    task = ScheduleTask(
        id=task_id,
        name=name,
        prompt=prompt,
        kind=kind,
        expr=expr if kind == "cron" else "",
        interval_seconds=interval_seconds,
        run_at=run_at,
        workspace=workspace,
        session_mode=session_mode,
        session_id=session_id,
        model=model,
        reasoning_effort=effort,
        enabled=enabled,
        created_at=existing.created_at if existing is not None else time.time(),
        last_run_at=existing.last_run_at if existing is not None else None,
        last_status=existing.last_status if existing is not None else None,
        last_error=existing.last_error if existing is not None else None,
        last_session_id=existing.last_session_id if existing is not None else None,
    )
    if task.kind == "once" and task.enabled and compute_next_run(task) is None:
        raise ValueError("单次定时时间必须晚于当前时间")
    task.next_run_at = compute_next_run(task)
    return task


def describe_schedule(task: ScheduleTask) -> str:
    """面向界面的简短调度规则文案。"""
    if task.kind == "cron":
        return task.expr
    if task.kind == "interval":
        seconds = task.interval_seconds or DEFAULT_INTERVAL_SECONDS
        if seconds % 86400 == 0:
            return f"每 {seconds // 86400} 天"
        if seconds % 3600 == 0:
            return f"每 {seconds // 3600} 小时"
        if seconds % 60 == 0:
            return f"每 {seconds // 60} 分钟"
        return f"每 {seconds} 秒"
    if task.run_at:
        try:
            dt = parse_run_at(task.run_at)
            return dt.strftime("%m-%d %H:%M:%S" if dt.second != 0 else "%m-%d %H:%M")
        except ValueError:
            return task.run_at
    return "单次"


def task_payload(task: ScheduleTask) -> dict[str, object]:
    """序列化给 Web 前端展示的字典（camelCase 字段）。"""
    return {
        "id": task.id,
        "name": task.name,
        "prompt": task.prompt,
        "kind": task.kind,
        "expr": task.expr,
        "intervalSeconds": task.interval_seconds,
        "runAt": task.run_at,
        "workspace": task.workspace,
        "sessionMode": task.session_mode,
        "sessionId": task.session_id,
        "model": task.model,
        "reasoningEffort": task.reasoning_effort,
        "enabled": task.enabled,
        "summary": describe_schedule(task),
        "createdAt": task.created_at,
        "lastRunAt": task.last_run_at,
        "lastStatus": task.last_status,
        "lastError": task.last_error,
        "lastSessionId": task.last_session_id,
        "nextRunAt": task.next_run_at,
    }


def _parse_schedules_data(data: object) -> list[ScheduleTask]:
    raw_items = data.get("schedules", []) if isinstance(data, dict) else []
    tasks: list[ScheduleTask] = []
    now = time.time()
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            if "session_mode" not in item:
                item = {
                    **item,
                    "session_mode": "session" if item.get("session_id") else "new",
                }
            task = ScheduleTask.model_validate(item)
            if task.enabled and task.next_run_at is None:
                task.next_run_at = compute_next_run(task, now)
            tasks.append(task)
        except ValueError as exc:
            _log.warning("schedules.json 有一条任务不合法，已跳过：%s", exc)
    return tasks


def read_schedules_snapshot(
    path: Path | None = None,
) -> tuple[list[ScheduleTask], ScheduleFileSignature, bool]:
    """读取定时任务列表及文件签名，返回 ``(tasks, signature, valid)``。

    文件不存在时返回 ``([], None, True)``；文件存在但 JSON 暂不可解析时返回 ``([], sig, False)``，
    便于调用方保留旧内存状态而不误清空任务。
    """
    target = path or schedules_path()
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return [], None, True
    except OSError as exc:
        _log.warning("读取 schedules.json 失败：%s", exc)
        return [], _signature_for_path(target), False
    sig = _signature_for_path(target, raw)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _log.warning("解析 schedules.json 失败：%s", exc)
        return [], sig, False
    return _parse_schedules_data(data), sig, True


def load_schedules(path: Path | None = None) -> list[ScheduleTask]:
    tasks, _, valid = read_schedules_snapshot(path)
    return tasks if valid else []


def _save_unlocked(tasks: list[ScheduleTask], target: Path) -> ScheduleFileSignature:
    raw = _atomic_write(target, {"schedules": [task.model_dump() for task in tasks]})
    return _signature_for_path(target, raw)


def save_schedules(tasks: list[ScheduleTask], path: Path | None = None) -> None:
    target = path or schedules_path()
    with schedules_lock(target):
        _save_unlocked(tasks, target)


def update_schedules_with_signature[T](
    mutator: Callable[[list[ScheduleTask]], tuple[list[ScheduleTask], T]],
    path: Path | None = None,
) -> tuple[list[ScheduleTask], T, ScheduleFileSignature]:
    """在跨进程排他锁内执行读-改-写，返回 ``(new_tasks, result, new_signature)``。"""
    target = path or schedules_path()
    with schedules_lock(target):
        tasks, _, valid = read_schedules_snapshot(target)
        if not valid:
            raise ValueError("schedules.json 内容损坏，无法安全修改；请先检查或修复该文件")
        new_tasks, result = mutator(list(tasks))
        sig = _save_unlocked(new_tasks, target)
        return new_tasks, result, sig


def update_schedules[T](
    mutator: Callable[[list[ScheduleTask]], tuple[list[ScheduleTask], T]],
    path: Path | None = None,
) -> tuple[list[ScheduleTask], T]:
    """在跨进程排他锁内执行读-改-写，避免多个进程相互覆盖。"""
    new_tasks, result, _ = update_schedules_with_signature(mutator, path=path)
    return new_tasks, result


def find_schedule_index(tasks: list[ScheduleTask], target: str) -> int | None:
    """按任务 ID 优先、名称其次查找下标。"""
    needle = target.strip()
    if not needle:
        return None
    for idx, task in enumerate(tasks):
        if task.id == needle:
            return idx
    for idx, task in enumerate(tasks):
        if task.name == needle:
            return idx
    return None


# ---- 文本格式化 -------------------------------------------------------------------


def format_timestamp_local(ts: float | None) -> str:
    """将 Unix 时间戳格式化为本地可读时间字符串。"""
    if ts is None:
        return "无"
    dt = datetime.fromtimestamp(ts).astimezone()
    fmt = "%Y-%m-%d %H:%M:%S" if dt.second != 0 else "%Y-%m-%d %H:%M"
    return dt.strftime(fmt)


def format_schedule_detail(
    task: ScheduleTask,
    *,
    heading: str | None = None,
    include_web_hint: bool = False,
) -> str:
    """格式化单条定时任务详情（供 Agent 工具与 CLI 共用）。"""
    state = "启用" if task.enabled else "停用"
    lines: list[str] = []
    if heading:
        lines.append(heading)
    lines.append(f"- ID：{task.id}")
    lines.append(f"- 名称：{task.name}（{state}）")
    lines.append(f"- 类型：{task.kind} · 规则：{describe_schedule(task)}")
    lines.append(f"- 下次执行（本地）：{format_timestamp_local(task.next_run_at)}")
    if task.session_id:
        lines.append(f"- 目标会话：续跑会话 {task.session_id}")
    else:
        lines.append("- 目标会话：每次触发新建独立会话")
    if task.workspace:
        lines.append(f"- 工作区：{task.workspace}")
    if task.model:
        lines.append(f"- 模型：{task.model}")
    if task.reasoning_effort:
        lines.append(f"- 思考强度：{task.reasoning_effort}")
    if task.last_status:
        last_line = f"- 上次执行：{task.last_status}（{format_timestamp_local(task.last_run_at)}）"
        if task.last_error:
            last_line += f" · {task.last_error}"
        lines.append(last_line)
    if include_web_hint:
        lines.append("提示：定时任务由 `xsgent web` 后台调度触发。")
    return "\n".join(lines)


def format_schedule_list(tasks: list[ScheduleTask]) -> str:
    """格式化定时任务列表（供 Agent 工具与 CLI 共用）。"""
    if not tasks:
        return "当前没有定时任务。"
    lines = [f"定时任务（共 {len(tasks)} 条）："]
    for task in tasks:
        mark = "启用" if task.enabled else "停用"
        next_str = format_timestamp_local(task.next_run_at) if task.enabled else "已停用"
        if task.session_mode == "new":
            sess_str = "每次新建会话"
        elif task.session_mode == "reuse":
            sess_str = f"专属复用 {task.session_id}" if task.session_id else "专属会话（首次新建）"
        else:
            sess_str = f"续跑 {task.session_id}" if task.session_id else "续跑会话"
        status = f" · 上次 {task.last_status}" if task.last_status else ""
        lines.append(
            f"- [{mark}] {task.name} ({task.id}) · {describe_schedule(task)}"
            f" · 下次 {next_str} · {sess_str}{status}"
        )
    lines.append("提示：定时任务由 `xsgent web` 后台调度触发。")
    return "\n".join(lines)


# ---- Agent 内置 schedule 工具 ------------------------------------------------------


class ScheduleToolArgs(BaseModel):
    """管理 xsgent 定时任务的参数。"""

    action: ScheduleAction = Field(
        description="操作类型：list / create / update / enable / disable / delete"
    )
    id: str | None = Field(
        default=None,
        description="目标任务 ID 或名称（update / enable / disable / delete 必填）",
    )
    name: str | None = Field(default=None, description="任务名称（create 必填，最多 80 字）")
    prompt: str | None = Field(
        default=None, description="触发时发送给助手的完整指令（create 必填）"
    )
    kind: ScheduleKind | None = Field(
        default=None,
        description="调度类型：cron / interval / once（create 必填或默认 cron）",
    )
    expr: str | None = Field(
        default=None, description="cron 模式的 5 字段表达式（分 时 日 月 周），如 */30 * * * *"
    )
    interval_seconds: int | None = Field(
        default=None,
        description="interval 模式的间隔秒数（60 到 2592000，即 1 分钟到 30 天）",
    )
    run_at: str | None = Field(
        default=None,
        description=(
            "once 模式的执行时间（ISO 8601 或 YYYY-MM-DD HH:MM，本地时区），与 delay_seconds 互斥"
        ),
    )
    delay_seconds: int | None = Field(
        default=None,
        description=(
            "once 模式的相对延迟秒数（正整数，如 600 表示 10 分钟后触发一次），与 run_at 互斥"
        ),
    )
    workspace: str | None = Field(
        default=None,
        description="本地工作区目录（create 留空时默认当前本地工作区；update 传空串可清空）",
    )
    session_mode: ScheduleSessionMode | None = Field(
        default=None,
        description=(
            "会话投递模式：reuse（默认，首次新建专属会话并持续复用）/ "
            "session（续跑指定或当前会话）/ new（每次新建独立会话）"
        ),
    )
    session_id: str | None = Field(
        default=None,
        description=(
            '目标会话：传 "current" 绑定当前会话续跑，留空则按 session_mode 处理，也可传指定会话 ID'
        ),
    )
    model: str | None = Field(default=None, description="可选模型覆盖（update 传空串可清空）")
    reasoning_effort: str | None = Field(
        default=None,
        description="可选思考强度覆盖（off/low/medium/high/xhigh；update 传空串可清空）",
    )
    enabled: bool | None = Field(default=None, description="是否启用（create 默认 true）")


SCHEDULE_TOOL_DESCRIPTION = (
    "管理 xsgent 定时任务（支持 cron / interval / once，保存在 ~/.xsgent/schedules.json，"
    "由 `xsgent web` 后台调度触发）。"
    '用于延后执行（如“10 分钟后再统计”用 kind="once" + delay_seconds=600）、定期巡检等场景；'
    '需保留当前对话上下文时传 session_id="current"，否则留空新建会话。'
    '只读模式下仅允许 action="list"。'
)


def schedule_tool_schema() -> ChatCompletionToolParam:
    """发给模型的 ``schedule`` 工具定义。"""
    return {
        "type": "function",
        "function": {
            "name": SCHEDULE_TOOL_NAME,
            "description": SCHEDULE_TOOL_DESCRIPTION,
            "parameters": ScheduleToolArgs.model_json_schema(),
        },
    }


def _resolve_session_id(
    raw_session_id: str | None, *, current_session_id: str | None
) -> str | None:
    if raw_session_id is None:
        return None
    stripped = raw_session_id.strip()
    if not stripped:
        return None
    if stripped.lower() == "current":
        if not current_session_id:
            raise ValueError('无法解析 session_id="current"：当前没有会话 ID')
        return current_session_id
    return stripped


def build_schedule_input(
    args: ScheduleToolArgs,
    *,
    existing: ScheduleTask | None = None,
    default_workspace: str = "",
    current_session_id: str | None = None,
    is_remote: bool = False,
) -> dict[str, object]:
    """将 ``ScheduleToolArgs`` 转换为 ``normalize_task`` 接受的原始字典。"""
    if existing is None:
        kind = args.kind
        if kind is None:
            if args.delay_seconds is not None or args.run_at is not None:
                kind = "once"
            elif args.interval_seconds is not None:
                kind = "interval"
            else:
                kind = "cron"
        raw_workspace = (
            args.workspace.strip()
            if args.workspace is not None and args.workspace.strip()
            else ("" if is_remote else default_workspace)
        )
        session_id = _resolve_session_id(args.session_id, current_session_id=current_session_id)
        payload: dict[str, object] = {
            "name": args.name or "",
            "prompt": args.prompt or "",
            "kind": kind,
            "workspace": raw_workspace,
            "session_mode": args.session_mode,
            "session_id": session_id,
            "enabled": True if args.enabled is None else args.enabled,
        }
        if kind == "cron":
            payload["expr"] = args.expr or ""
        elif kind == "interval":
            if args.interval_seconds is not None:
                payload["interval_seconds"] = args.interval_seconds
        else:
            if args.run_at is not None:
                payload["run_at"] = args.run_at
            if args.delay_seconds is not None:
                payload["delay_seconds"] = args.delay_seconds
        if args.model is not None:
            payload["model"] = args.model
        if args.reasoning_effort is not None:
            payload["reasoning_effort"] = args.reasoning_effort
        return payload

    kind = args.kind if args.kind is not None else existing.kind
    payload = {
        "id": existing.id,
        "name": args.name if args.name is not None else existing.name,
        "prompt": args.prompt if args.prompt is not None else existing.prompt,
        "kind": kind,
        "workspace": args.workspace if args.workspace is not None else existing.workspace,
        "session_mode": (
            args.session_mode
            if args.session_mode is not None
            else (
                "session"
                if (args.session_id is not None and args.session_id.strip())
                else ("reuse" if args.session_id == "" else existing.session_mode)
            )
        ),
        "session_id": (
            _resolve_session_id(args.session_id, current_session_id=current_session_id)
            if args.session_id is not None
            else existing.session_id
        ),
        "model": args.model if args.model is not None else existing.model,
        "reasoning_effort": (
            args.reasoning_effort
            if args.reasoning_effort is not None
            else existing.reasoning_effort
        ),
        "enabled": args.enabled if args.enabled is not None else existing.enabled,
    }
    if kind == "cron":
        payload["expr"] = args.expr if args.expr is not None else existing.expr
    elif kind == "interval":
        if args.interval_seconds is not None:
            payload["interval_seconds"] = args.interval_seconds
        elif existing.interval_seconds is not None:
            payload["interval_seconds"] = existing.interval_seconds
    else:
        if args.delay_seconds is not None and args.run_at is not None:
            raise ValueError("单次定时不能同时指定 run_at 和 delay_seconds")
        if args.delay_seconds is not None:
            payload["delay_seconds"] = args.delay_seconds
        elif args.run_at is not None:
            payload["run_at"] = args.run_at
        elif existing.run_at is not None:
            payload["run_at"] = existing.run_at
    return payload


def execute_schedule_action(
    args: ScheduleToolArgs,
    *,
    read_only: bool = False,
    default_workspace: str = "",
    current_session_id: str | None = None,
    is_remote: bool = False,
    path: Path | None = None,
) -> tuple[str, bool]:
    """执行一次 Agent ``schedule`` 工具调用，返回 ``(输出文本, 是否变更了磁盘)``。"""
    action = args.action
    if action == "list":
        tasks, _, valid = read_schedules_snapshot(path)
        if not valid:
            return "错误：schedules.json 内容损坏，无法读取定时任务。", False
        return format_schedule_list(tasks), False

    if read_only:
        return '错误：只读模式（read-only）下不能修改定时任务，仅允许 action="list"。', False

    try:
        if action == "create":

            def _create(tasks: list[ScheduleTask]) -> tuple[list[ScheduleTask], ScheduleTask]:
                if len(tasks) >= MAX_SCHEDULES:
                    raise ValueError(f"定时任务数量已达上限 {MAX_SCHEDULES}")
                raw = build_schedule_input(
                    args,
                    default_workspace=default_workspace,
                    current_session_id=current_session_id,
                    is_remote=is_remote,
                )
                task = normalize_task(raw)
                tasks.append(task)
                return tasks, task

            _, created = update_schedules(_create, path=path)
            note = (
                "\n注意：当前为远程工作区，未写入远端目录路径；"
                '建议绑定 session_id="current" 或显式指定本机 workspace。'
                if is_remote and not created.workspace and not created.session_id
                else ""
            )
            return (
                format_schedule_detail(
                    created,
                    heading=f"已创建定时任务：{created.name}",
                    include_web_hint=True,
                )
                + note,
                True,
            )

        target = (args.id or "").strip()
        if not target:
            return f"错误：action={action!r} 需要提供 id（任务 ID 或名称）。", False

        if action == "update":

            def _update(tasks: list[ScheduleTask]) -> tuple[list[ScheduleTask], ScheduleTask]:
                idx = find_schedule_index(tasks, target)
                if idx is None:
                    raise ValueError(f"未找到定时任务：{target}")
                existing = tasks[idx]
                raw = build_schedule_input(
                    args,
                    existing=existing,
                    default_workspace=default_workspace,
                    current_session_id=current_session_id,
                    is_remote=is_remote,
                )
                updated = normalize_task(raw, existing=existing)
                tasks[idx] = updated
                return tasks, updated

            _, updated = update_schedules(_update, path=path)
            return (
                format_schedule_detail(
                    updated,
                    heading=f"已更新定时任务：{updated.name}",
                    include_web_hint=True,
                ),
                True,
            )

        if action in ("enable", "disable"):
            enabled = action == "enable"

            def _toggle(tasks: list[ScheduleTask]) -> tuple[list[ScheduleTask], ScheduleTask]:
                idx = find_schedule_index(tasks, target)
                if idx is None:
                    raise ValueError(f"未找到定时任务：{target}")
                task = tasks[idx]
                updated = task.model_copy(update={"enabled": enabled})
                updated.next_run_at = compute_next_run(updated) if enabled else None
                if enabled and updated.kind == "once" and updated.next_run_at is None:
                    raise ValueError("单次定时时间已过期，请先用 update 修改执行时间再启用")
                tasks[idx] = updated
                return tasks, updated

            _, updated = update_schedules(_toggle, path=path)
            verb = "启用" if enabled else "停用"
            return (
                format_schedule_detail(
                    updated,
                    heading=f"已{verb}定时任务：{updated.name}",
                    include_web_hint=True,
                ),
                True,
            )

        if action == "delete":

            def _delete(tasks: list[ScheduleTask]) -> tuple[list[ScheduleTask], ScheduleTask]:
                idx = find_schedule_index(tasks, target)
                if idx is None:
                    raise ValueError(f"未找到定时任务：{target}")
                removed = tasks.pop(idx)
                return tasks, removed

            _, removed = update_schedules(_delete, path=path)
            return f"已删除定时任务：{removed.name} ({removed.id})", True

    except ValueError as exc:
        return f"错误：{exc}", False

    return f"错误：不支持的 action：{action!r}", False
