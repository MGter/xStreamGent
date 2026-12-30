"""Web update 域操作（0046 U4）：状态查询、离线验签检查、CAS 安装/取消/回滚。"""

from __future__ import annotations

import asyncio
from typing import Any

from xsgent.app.update import UpdateError, UpdateService
from xsgent.web.hub_types import Client, HubError
from xsgent.web.protocol import (
    OpRouter,
    UpdateCancelRequest,
    UpdateCheckRequest,
    UpdateInstallRequest,
    UpdateRollbackRequest,
    UpdateStatusRequest,
)


def _service_for(hub: Any) -> UpdateService:
    svc = getattr(hub, "update_service", None)
    if isinstance(svc, UpdateService):
        return svc
    return UpdateService()


async def handle_update_status(hub: Any, client: Client, req: UpdateStatusRequest) -> Any:
    del req
    svc = _service_for(hub)
    return await asyncio.to_thread(svc.status, client_ip=client.client_ip)


async def handle_update_check(hub: Any, client: Client, req: UpdateCheckRequest) -> Any:
    del req
    svc = _service_for(hub)
    try:
        return await asyncio.to_thread(svc.check, client_ip=client.client_ip)
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_install(hub: Any, client: Client, req: UpdateInstallRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await asyncio.to_thread(
            svc.request_install,
            target_tag=req.target_tag,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_cancel(hub: Any, client: Client, req: UpdateCancelRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await asyncio.to_thread(
            svc.request_cancel,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_rollback(hub: Any, client: Client, req: UpdateRollbackRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await asyncio.to_thread(
            svc.request_rollback,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


def register(router: OpRouter) -> None:
    router.register("update.status", UpdateStatusRequest, None, handle_update_status)
    router.register("update.check", UpdateCheckRequest, None, handle_update_check)
    router.register("update.install", UpdateInstallRequest, None, handle_update_install)
    router.register("update.cancel", UpdateCancelRequest, None, handle_update_cancel)
    router.register("update.rollback", UpdateRollbackRequest, None, handle_update_rollback)
