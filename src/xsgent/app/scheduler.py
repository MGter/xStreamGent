"""定时任务调度：支持 5 字段 cron、固定间隔（interval）与单次定时（once）。

纯标准库实现，不引入外部依赖；配置保存在 ``~/.xsgent/schedules.json``（原子写入）。
``Web`` 服务的 ``Hub`` 会在后台定时检查到期任务并触发对应会话的回合。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from xsgent.config import normalize_model_name, normalize_reasoning_effort, xsgent_home
from xsgent.logs import get_logger

_log = get_logger("scheduler")

ScheduleKind = Literal["cron", "interval", "once"]
ScheduleStatus = Literal["ok", "failed", "running", "skipped"]

DEFAULT_INTERVAL_SECONDS = 3600
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 30 * 86400
MAX_SCHEDULE_NAME_CHARS = 80
MAX_SCHEDULE_PROMPT_CHARS = 16_000
MAX_SCHEDULES = 100

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_CRON_PART_RE = re.compile(r"^(\*|\d+|\d+-\d+)(?:/(\d+))?$")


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
            # 跳到下个月 1 日 00:00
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
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt.astimezone()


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
    session_id: str | None = None  # 为空时每次运行新建会话；有值时续跑该会话
    model: str | None = None
    reasoning_effort: str | None = None
    enabled: bool = True
    created_at: float = Field(default_factory=time.time)
    last_run_at: float | None = None
    last_status: ScheduleStatus | None = None
    last_error: str | None = None
    last_session_id: str | None = None
    next_run_at: float | None = None


def schedules_path() -> Path:
    return xsgent_home() / "schedules.json"


def _atomic_write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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
    """校验并规范化来自接口或界面的定时任务表单。"""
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
        at_raw = str(raw.get("run_at", raw.get("runAt", ""))).strip()
        parsed_dt = parse_run_at(at_raw)
        run_at = parsed_dt.isoformat(timespec="minutes")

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
            return dt.strftime("%m-%d %H:%M")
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


def load_schedules(path: Path | None = None) -> list[ScheduleTask]:
    target = path or schedules_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw_items = data.get("schedules", []) if isinstance(data, dict) else []
    tasks: list[ScheduleTask] = []
    now = time.time()
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            task = ScheduleTask.model_validate(item)
            if task.enabled and task.next_run_at is None:
                task.next_run_at = compute_next_run(task, now)
            tasks.append(task)
        except ValueError as exc:
            _log.warning("schedules.json 有一条任务不合法，已跳过：%s", exc)
    return tasks


def save_schedules(tasks: list[ScheduleTask], path: Path | None = None) -> None:
    target = path or schedules_path()
    _atomic_write(target, {"schedules": [task.model_dump() for task in tasks]})
