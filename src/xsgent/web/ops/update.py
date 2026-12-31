"""Web update 域操作（0046 U4）：状态查询、离线验签检查、CAS 安装/取消/回滚。"""

from __future__ import annotations

import asyncio
from typing import Any

from xsgent.app.evaluation import EvaluationError
from xsgent.app.update import UpdateError, UpdateService
from xsgent.web.hub_types import Client, HubError
from xsgent.web.protocol import (
    OpRouter,
    UpdateCancelRequest,
    UpdateCheckRequest,
    UpdateDevBranchesRequest,
    UpdateDevCheckRequest,
    UpdateDevInstallRequest,
    UpdateGitSyncRequest,
    UpdateInstallRequest,
    UpdateRollbackRequest,
    UpdateStatusRequest,
    UpdateSwitchRequest,
)


def _service_for(hub: Any) -> UpdateService:
    svc = getattr(hub, "update_service", None)
    if isinstance(svc, UpdateService):
        return svc
    return UpdateService()


async def _run_mutation(hub: Any, name: str, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    runner: Any = getattr(hub, "run_update_worker", None)
    if runner is not None:
        return await runner(name, fn, *args, **kwargs)
    return await asyncio.to_thread(fn, *args, **kwargs)


async def handle_update_status(hub: Any, client: Client, req: UpdateStatusRequest) -> Any:
    del req
    svc = _service_for(hub)
    return await asyncio.to_thread(svc.status, client_ip=client.client_ip)


async def handle_update_check(hub: Any, client: Client, req: UpdateCheckRequest) -> Any:
    svc = _service_for(hub)
    try:
        # Check stores a candidate and revision in the update journal.
        return await _run_mutation(
            hub,
            "check",
            svc.check,
            channel=req.channel,
            proxy_url=req.proxy_url,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_install(hub: Any, client: Client, req: UpdateInstallRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await _run_mutation(
            hub,
            "install",
            svc.request_install,
            target_tag=req.target_tag,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            channel=req.channel,
            proxy_url=req.proxy_url,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_cancel(hub: Any, client: Client, req: UpdateCancelRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await _run_mutation(
            hub,
            "cancel",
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
        return await _run_mutation(
            hub,
            "rollback",
            svc.request_rollback,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_switch(hub: Any, client: Client, req: UpdateSwitchRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await _run_mutation(
            hub,
            "switch",
            svc.request_switch,
            target_dir=req.target_dir,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            allow_incompatible=req.allow_incompatible,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_dev_branches(
    hub: Any, client: Client, req: UpdateDevBranchesRequest
) -> Any:
    svc = _service_for(hub)
    try:
        return await asyncio.to_thread(
            svc.dev_branches,
            proxy_url=req.proxy_url,
            source=req.source,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_dev_check(hub: Any, client: Client, req: UpdateDevCheckRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await _run_mutation(
            hub,
            "dev-check",
            svc.dev_check,
            branch=req.branch,
            proxy_url=req.proxy_url,
            source=req.source,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_dev_install(hub: Any, client: Client, req: UpdateDevInstallRequest) -> Any:
    svc = _service_for(hub)
    try:
        return await _run_mutation(
            hub,
            "dev-install",
            svc.request_dev_install,
            target_sha=req.target_sha,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            branch=req.branch,
            allow_unverified_dev=req.allow_unverified_dev,
            proxy_url=req.proxy_url,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc


async def handle_update_git_sync(hub: Any, client: Client, req: UpdateGitSyncRequest) -> Any:
    svc = _service_for(hub)
    sync_guard = getattr(getattr(hub, "update_control", None), "evaluation_source_sync", None)

    def sync(**kwargs: Any) -> Any:
        if sync_guard is not None:
            return sync_guard(svc.request_git_sync, **kwargs)
        return svc.request_git_sync(**kwargs)

    try:
        return await _run_mutation(
            hub,
            "git-sync",
            sync,
            branch=req.branch,
            run_uv_sync=req.run_uv_sync,
            allow_unverified_dev=req.allow_unverified_dev,
            proxy_url=req.proxy_url,
            client_ip=client.client_ip,
        )
    except UpdateError as exc:
        raise HubError(str(exc), code=exc.code) from exc
    except EvaluationError as exc:
        raise HubError(str(exc)) from exc


def register(router: OpRouter) -> None:
    router.register("update.status", UpdateStatusRequest, None, handle_update_status)
    router.register("update.check", UpdateCheckRequest, None, handle_update_check)
    router.register("update.install", UpdateInstallRequest, None, handle_update_install)
    router.register("update.cancel", UpdateCancelRequest, None, handle_update_cancel)
    router.register("update.rollback", UpdateRollbackRequest, None, handle_update_rollback)
    router.register("update.switch", UpdateSwitchRequest, None, handle_update_switch)
    router.register(
        "update.dev_branches", UpdateDevBranchesRequest, None, handle_update_dev_branches
    )
    router.register("update.dev_check", UpdateDevCheckRequest, None, handle_update_dev_check)
    router.register("update.dev_install", UpdateDevInstallRequest, None, handle_update_dev_install)
    router.register("update.git_sync", UpdateGitSyncRequest, None, handle_update_git_sync)
