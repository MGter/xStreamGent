"""Web schedules 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

from typing import Any

from xsgent.app import scheduler as sched
from xsgent.logs import get_logger
from xsgent.web.hub_types import (
    Client,
    HubError,
    text_arg,
)
from xsgent.web.protocol import (
    OkResponse,
    OpRouter,
    SchedulesDeleteRequest,
    SchedulesListRequest,
    SchedulesResponse,
    SchedulesRunRequest,
    SchedulesSaveRequest,
    SchedulesToggleRequest,
    wire_args,
)

_log = get_logger(__name__)


async def handle_schedules_delete(hub: Any, client: Client, req: SchedulesDeleteRequest) -> Any:
    args = wire_args(req)
    del client
    task_id = text_arg(args, "id")

    def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
        idx = sched.find_schedule_index(tasks, task_id)
        if idx is None:
            raise ValueError(f"未找到定时任务：{task_id}")
        del tasks[idx]
        return tasks, None

    try:
        hub.schedules, _, hub.schedules_sig = sched.update_schedules_with_signature(_mutate)
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    hub.broadcast_schedules()
    return hub.schedule_rows()


async def handle_schedules_list(hub: Any, client: Client, req: SchedulesListRequest) -> Any:
    del client
    hub.sync_schedules_from_disk(force_broadcast=True)
    return hub.schedule_rows()


async def handle_schedules_run(hub: Any, client: Client, req: SchedulesRunRequest) -> Any:
    args = wire_args(req)
    del client
    hub.sync_schedules_from_disk(force_broadcast=True)
    task_id = text_arg(args, "id")
    hub.find_schedule(task_id)
    if task_id in hub.running_schedules:
        raise HubError("该定时任务正在运行")
    hub.spawn(hub.run_schedule(task_id, manual=True), f"schedule-{task_id}")
    return {"ok": True}


async def handle_schedules_save(hub: Any, client: Client, req: SchedulesSaveRequest) -> Any:
    args = wire_args(req)
    del client
    raw = args.get("task")
    if not isinstance(raw, dict):
        raise HubError("参数 task 不合法")
    task_id = str(raw.get("id", "")).strip()

    def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
        existing_index: int | None = None
        existing: sched.ScheduleTask | None = None
        if task_id:
            for idx, item in enumerate(tasks):
                if item.id == task_id:
                    existing_index = idx
                    existing = item
                    break
        if existing is None and len(tasks) >= sched.MAX_SCHEDULES:
            raise ValueError(f"定时任务数量已达上限 {sched.MAX_SCHEDULES}")
        task = sched.normalize_task(raw, existing=existing)
        if existing_index is not None:
            tasks[existing_index] = task
        else:
            tasks.append(task)
        return tasks, None

    try:
        hub.schedules, _, hub.schedules_sig = sched.update_schedules_with_signature(_mutate)
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    hub.broadcast_schedules()
    return hub.schedule_rows()


async def handle_schedules_toggle(hub: Any, client: Client, req: SchedulesToggleRequest) -> Any:
    args = wire_args(req)
    del client
    task_id = text_arg(args, "id")
    has_enabled = "enabled" in args

    def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
        idx = sched.find_schedule_index(tasks, task_id)
        if idx is None:
            raise ValueError(f"未找到定时任务：{task_id}")
        task = tasks[idx]
        enabled = bool(args["enabled"]) if has_enabled else not task.enabled
        updated = task.model_copy(update={"enabled": enabled})
        updated.next_run_at = sched.compute_next_run(updated) if enabled else None
        if enabled and updated.kind == "once" and updated.next_run_at is None:
            raise ValueError("单次定时时间已过期，请先修改执行时间再启用")
        tasks[idx] = updated
        return tasks, None

    try:
        hub.schedules, _, hub.schedules_sig = sched.update_schedules_with_signature(_mutate)
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    hub.broadcast_schedules()
    return hub.schedule_rows()


def register(router: OpRouter) -> None:
    router.register(
        "schedules.delete", SchedulesDeleteRequest, SchedulesResponse, handle_schedules_delete
    )
    router.register(
        "schedules.list", SchedulesListRequest, SchedulesResponse, handle_schedules_list
    )
    router.register("schedules.run", SchedulesRunRequest, OkResponse, handle_schedules_run)
    router.register(
        "schedules.save", SchedulesSaveRequest, SchedulesResponse, handle_schedules_save
    )
    router.register(
        "schedules.toggle", SchedulesToggleRequest, SchedulesResponse, handle_schedules_toggle
    )
