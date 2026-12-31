"""CLI 统一更新中心（0046 U5-C，L4）。

通过 L3 ``xsgent.app.update_client`` 连接本机受管 Web ``/ws`` 控制面，
提供交互式 7 项菜单与非交互子命令（status / check / install / rollback / switch / wait / cancel）。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from collections.abc import Coroutine
from typing import Any

import click

from xsgent.app.update import (
    EXIT_OK,
    EXIT_UPDATE_AVAILABLE,
)
from xsgent.app.update_client import (
    ACTIVE_UPDATE_STATES,
    EXIT_INTERRUPTED,
    NON_CANCELLABLE_STATES,
    UpdateClientError,
    UpdateRpcClient,
    check_cli_protocol_capability,
    discover_and_connect,
    read_local_offline_snapshot,
    validate_download_proxy,
    validate_operation_id,
    wait_for_operation,
)

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_NO_SYSTEMD_ERROR = (
    "--no-systemd 已废弃并被拒绝：受管 RPC 模式的更新事务由监督器统一接手执行，"
    "不再支持“仅写入事务文件不执行”。请移除 --no-systemd 后重试。"
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


class _MenuLoop:
    """One live asyncio loop for the full synchronous TTY menu.

    Prompting remains on the main thread (Ctrl+C works normally); the RPC
    reader stays live while the user considers a choice.
    """

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._stop = asyncio.Event()
        self._thread = threading.Thread(target=self._serve, name="xsgent-update-menu")

    def _serve(self) -> None:
        with asyncio.Runner(loop_factory=lambda: self.loop) as runner:
            runner.run(self._stop.wait())

    def __enter__(self) -> _MenuLoop:
        self._thread.start()
        return self

    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result()
        except KeyboardInterrupt:
            future.cancel()
            raise

    def __exit__(self, *_args: Any) -> None:
        self.loop.call_soon_threadsafe(self._stop.set)
        self._thread.join()


def _resolve_url(ctx: click.Context, local_url: str) -> str:
    if local_url.strip():
        return local_url.strip()
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    return str(obj.get("web_url") or "").strip()


def _emit_json(payload: dict[str, Any]) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_error(exc: UpdateClientError, *, as_json: bool) -> None:
    if as_json:
        _emit_json({"error": str(exc), "code": exc.code, "exitCode": exc.exit_code})
    else:
        click.echo(f"错误 [{exc.code}]：{exc}", err=True)


def _channel_label(channel: str) -> str:
    mapping = {"stable": "Stable", "preview": "Preview", "dev": "Source", "source": "Source"}
    return mapping.get((channel or "").lower(), channel or "Stable")


def _state_label(state: str, pending_action: str = "", cancel_requested: bool = False) -> str:
    if state == "idle" and not pending_action:
        return "空闲"
    parts = [state or "未知"]
    if pending_action:
        parts.append(f"动作={pending_action}")
    if cancel_requested:
        parts.append("已请求取消")
    return " / ".join(parts)


def _require_mutation_capability(*, as_json: bool) -> None:
    ok, reason = check_cli_protocol_capability()
    if not ok:
        exc = UpdateClientError(reason, code="protocol_incompatible", exit_code=1)
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)


def _require_can_mutate(status: dict[str, Any]) -> None:
    if not status.get("canMutate"):
        reason = str(status.get("mutationBlockedReason") or "当前实例不支持在线更新写操作")
        raise UpdateClientError(reason, code="mutation_blocked", exit_code=1)


def _progress_printer(*, as_json: bool):
    def _on_status(st: dict[str, Any]) -> None:
        msg = (
            f"[更新进度] 状态={st.get('state', '')} "
            f"rev={st.get('stateRevision', 0)} "
            f"pending={st.get('pendingAction') or '-'}"
        )
        click.echo(msg, err=as_json)

    return _on_status


def _print_status_human(data: dict[str, Any], *, service_url: str = "") -> None:
    install = _as_dict(data.get("install"))
    version = str(install.get("version") or "unknown")
    mode = str(install.get("installMode") or "unknown")
    channel = _channel_label(str(data.get("currentChannel") or install.get("channel") or "stable"))
    commit = str(data.get("currentCommit") or "")
    commit_suffix = f" · {commit[:12]}" if commit else ""
    state_text = _state_label(
        str(data.get("state") or ""),
        str(data.get("pendingAction") or ""),
        bool(data.get("cancelRequested")),
    )
    click.echo(
        f"v{version} ({mode} · {channel}{commit_suffix}) | "
        f"状态: {state_text} | "
        f"rev={data.get('stateRevision', 0)} | "
        f"可回滚: {'是' if data.get('rollbackSafe') else '否'}"
    )
    if service_url:
        click.echo(f"服务: {service_url}")
    if data.get("operationId"):
        click.echo(f"当前事务: {data['operationId']}")
    last_err = data.get("lastError")
    if isinstance(last_err, dict) and last_err.get("message"):
        click.echo(f"最近错误 [{last_err.get('code', '')}]: {last_err['message']}")
    if data.get("mutationBlockedReason"):
        click.echo(f"提示: {data['mutationBlockedReason']}")
    if data.get("readOnlyOffline"):
        hints = data.get("startHints") or ["xsgent web --no-open"]
        click.echo("Web 服务当前未运行（已降级为本地只读快照）。启动指引：")
        for hint in hints:
            click.echo(f"  {hint}")


def _extract_check_candidate(
    channel: str, check_data: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    if channel == "source":
        raw_dev = check_data.get("devCandidate")
        cand: dict[str, Any] = raw_dev if isinstance(raw_dev, dict) else {}
        # Actual managed RPC returns devCandidate.sha and currentCommit, not
        # updateAvailable. Source worktrees report gitDev instead.
        sha = str(cand.get("sha") or "").lower()
        if _SHA40_RE.fullmatch(sha):
            return sha != str(check_data.get("currentCommit") or "").lower(), cand
        git_dev = _as_dict(check_data.get("gitDev"))
        behind = git_dev.get("behindCount")
        return isinstance(behind, int) and behind > 0, git_dev
    raw_cand = (
        check_data.get("previewCandidate") if channel == "preview" else check_data.get("candidate")
    )
    cand = raw_cand if isinstance(raw_cand, dict) else {}
    available = bool(
        check_data.get("previewUpdateAvailable")
        if channel == "preview" and "previewUpdateAvailable" in check_data
        else check_data.get("updateAvailable")
    )
    return available, cand


def _interactive_install_channel(
    runner: _MenuLoop,
    client: UpdateRpcClient,
    channel: str,
    proxy_url: str,
) -> None:
    status = runner.run(client.call("update.status", {}))
    ok, reason = check_cli_protocol_capability()
    if not ok:
        click.echo(f"无法提交：{reason}", err=True)
        return
    if not status.get("canMutate"):
        click.echo(
            f"当前不可提交写操作：{status.get('mutationBlockedReason') or '受限'}",
            err=True,
        )
        return

    if channel == "source":
        git_dev = status.get("gitDev")
        install = _as_dict(status.get("install"))
        if install.get("installMode") != "managed" and isinstance(git_dev, dict):
            click.echo(
                "当前为本地 Git 源码工作树（非受管安装）：请先停止 Web 服务后手动 "
                "git pull 并同步依赖，CLI 不会自动执行原地 git sync。"
            )
            return
        check_data = runner.run(
            client.call("update.dev_check", {"branch": "master", "proxyUrl": proxy_url})
        )
        available, cand = _extract_check_candidate("source", check_data)
        sha = str(cand.get("commit") or cand.get("sha") or "")
        if not available or not sha:
            click.echo("当前已是最新 master 快照，无需部署。")
            return
        click.echo(f"目标 Source 快照：branch=master · SHA={sha}")
        click.echo(
            "安全警告：Source 快照未经正式 Ed25519 签名，且不提供数据向后兼容保证，"
            "升级后用户数据可能无法回滚。"
        )
        confirm = click.prompt("输入 YES 确认部署未签名 Source 快照（其他任意键取消）", default="")
        if confirm.strip() != "YES":
            click.echo("已取消。")
            return
        op_id = validate_operation_id(None)
        rev = int(check_data.get("stateRevision", status.get("stateRevision", 0)))
        click.echo(f"正在提交 Source 部署事务 operationId={op_id} ...")
        res = runner.run(
            client.call(
                "update.dev_install",
                {
                    "targetSha": sha,
                    "expectedRevision": rev,
                    "operationId": op_id,
                    "allowUnverifiedDev": True,
                    "proxyUrl": proxy_url,
                },
                is_mutation=True,
            )
        )
        click.echo(f"已受理：operationId={res.get('operationId', op_id)}")
        try:
            verdict = runner.run(
                wait_for_operation(
                    operation_id=op_id,
                    explicit_url=client.endpoint.base_url,
                    expected_action="dev_install",
                    expected_target_commit=sha,
                    expected_channel="dev",
                    on_status=_progress_printer(as_json=False),
                )
            )
            click.echo(f"结果 [{verdict.outcome}]：{verdict.message}")
        except KeyboardInterrupt:
            click.echo("\n已退出等待（后台事务仍在由监督器继续执行）。")
        return

    check_data = runner.run(
        client.call("update.check", {"channel": channel, "proxyUrl": proxy_url})
    )
    available, cand = _extract_check_candidate(channel, check_data)
    if not available or not cand:
        if check_data.get("releaseFound") is False:
            click.echo(f"未找到可用的 {_channel_label(channel)} 正式发布。")
        else:
            click.echo(f"{_channel_label(channel)} 当前已是最新版本。")
        return

    tag = str(cand.get("tag") or "")
    ver = str(cand.get("version") or "")
    commit = str(cand.get("commit") or "")
    click.echo(f"发现 {_channel_label(channel)} 新版本：v{ver} ({tag})")
    if commit:
        click.echo(f"  提交 SHA：{commit}")
    click.echo("  签名状态：已通过 Ed25519 离线验签")
    if cand.get("sizeBytes"):
        click.echo(f"  包体积：{cand['sizeBytes']} bytes")
    if not click.confirm("确认提交更新事务？", default=False):
        click.echo("已取消。")
        return
    op_id = validate_operation_id(None)
    rev = int(check_data.get("stateRevision", status.get("stateRevision", 0)))
    click.echo(f"正在提交更新事务 operationId={op_id} ...")
    res = runner.run(
        client.call(
            "update.install",
            {
                "targetTag": tag,
                "channel": channel,
                "expectedRevision": rev,
                "operationId": op_id,
                "proxyUrl": proxy_url,
            },
            is_mutation=True,
        )
    )
    click.echo(f"已受理：operationId={res.get('operationId', op_id)}")
    try:
        verdict = runner.run(
            wait_for_operation(
                operation_id=op_id,
                explicit_url=client.endpoint.base_url,
                expected_action="install",
                expected_target_version=ver,
                expected_target_commit=commit,
                expected_channel=channel,
                on_status=_progress_printer(as_json=False),
            )
        )
        click.echo(f"结果 [{verdict.outcome}]：{verdict.message}")
    except KeyboardInterrupt:
        click.echo("\n已退出等待（后台事务仍在由监督器继续执行）。")


def _interactive_versions_menu(runner: _MenuLoop, client: UpdateRpcClient) -> None:
    status = runner.run(client.call("update.status", {}))
    versions = status.get("installedVersions")
    if not isinstance(versions, list) or not versions:
        click.echo("未发现可切换的已安装版本目录。")
        return
    click.echo("已安装版本列表：")
    for idx, item in enumerate(versions, 1):
        if not isinstance(item, dict):
            continue
        mark = " [当前]" if item.get("isCurrent") else ""
        safe = "可安全回滚" if item.get("switchSafe") else "不兼容/需显式确认"
        click.echo(
            f"  {idx}. {item.get('dir', '')} | v{item.get('version', '')} · "
            f"{_channel_label(str(item.get('channel') or ''))} ({safe}){mark}"
        )
    action = click.prompt("输入 r 回滚上一安全版本、输入序号切换版本、或回车返回", default="")
    action = action.strip()
    if not action:
        return
    ok, reason = check_cli_protocol_capability()
    if not ok:
        click.echo(f"无法提交：{reason}", err=True)
        return
    if action.lower() == "r":
        if not (status.get("hasPrevious") and status.get("rollbackSafe")):
            click.echo("当前不满足安全回滚条件。", err=True)
            return
        if not click.confirm("确认回滚到上一安全版本？", default=False):
            return
        op_id = validate_operation_id(None)
        rev = int(status.get("stateRevision", 0))
        click.echo(f"正在提交回滚事务 operationId={op_id} ...")
        runner.run(
            client.call(
                "update.rollback",
                {"expectedRevision": rev, "operationId": op_id},
                is_mutation=True,
            )
        )
        try:
            verdict = runner.run(
                wait_for_operation(
                    operation_id=op_id,
                    explicit_url=client.endpoint.base_url,
                    expected_action="rollback",
                    on_status=_progress_printer(as_json=False),
                )
            )
            click.echo(f"结果 [{verdict.outcome}]：{verdict.message}")
        except KeyboardInterrupt:
            click.echo("\n已退出等待（后台事务仍在执行）。")
        return

    if not action.isdigit():
        click.echo("无效输入。")
        return
    sel = int(action) - 1
    if not (0 <= sel < len(versions)) or not isinstance(versions[sel], dict):
        click.echo("序号超出范围。")
        return
    chosen = versions[sel]
    target_dir = str(chosen.get("dir") or "")
    if chosen.get("isCurrent"):
        click.echo("目标即为当前运行版本。")
        return
    allow_incompat = False
    if not chosen.get("switchSafe"):
        click.echo("警告：该版本未证明数据向后兼容，强制切换可能导致数据异常。")
        if click.prompt("输入 YES 确认强制切换（其他任意键取消）", default="").strip() != "YES":
            click.echo("已取消。")
            return
        allow_incompat = True
    elif not click.confirm(f"确认切换到 {target_dir}？", default=False):
        return
    op_id = validate_operation_id(None)
    rev = int(status.get("stateRevision", 0))
    click.echo(f"正在提交切换事务 operationId={op_id} ...")
    runner.run(
        client.call(
            "update.switch",
            {
                "targetDir": target_dir,
                "expectedRevision": rev,
                "operationId": op_id,
                "allowIncompatible": allow_incompat,
            },
            is_mutation=True,
        )
    )
    try:
        verdict = runner.run(
            wait_for_operation(
                operation_id=op_id,
                explicit_url=client.endpoint.base_url,
                expected_action="switch",
                expected_target_dir=target_dir,
                on_status=_progress_printer(as_json=False),
            )
        )
        click.echo(f"结果 [{verdict.outcome}]：{verdict.message}")
    except KeyboardInterrupt:
        click.echo("\n已退出等待（后台事务仍在执行）。")


def _interactive_tx_menu(runner: _MenuLoop, client: UpdateRpcClient) -> None:
    status = runner.run(client.call("update.status", {}))
    _print_status_human(status, service_url=client.endpoint.base_url)
    state = str(status.get("state") or "")
    op_id = str(status.get("operationId") or "")
    active = bool(status.get("pendingAction")) or state in ACTIVE_UPDATE_STATES
    if not active or not op_id:
        return
    choice = click.prompt("输入 w 等待完成、c 请求取消、或回车返回", default="").strip().lower()
    if choice == "w":
        try:
            verdict = runner.run(
                wait_for_operation(
                    operation_id=op_id,
                    explicit_url=client.endpoint.base_url,
                    on_status=_progress_printer(as_json=False),
                )
            )
            click.echo(f"结果 [{verdict.outcome}]：{verdict.message}")
        except KeyboardInterrupt:
            click.echo("\n已退出等待（未取消后台事务）。")
    elif choice == "c":
        ok, reason = check_cli_protocol_capability()
        if not ok:
            click.echo(f"无法提交：{reason}", err=True)
            return
        if state in NON_CANCELLABLE_STATES:
            click.echo(f"当前阶段（{state}）已进入不可取消窗口。", err=True)
            return
        if not click.confirm(f"确认请求取消事务 {op_id}？", default=False):
            return
        res = runner.run(
            client.call(
                "update.cancel",
                {
                    "expectedRevision": int(status.get("stateRevision", 0)),
                    "operationId": op_id,
                },
                is_mutation=True,
            )
        )
        click.echo(f"已提交取消意图：cancelRequested={res.get('cancelRequested', True)}")


def _run_interactive_menu(web_url: str) -> None:
    with _MenuLoop() as runner:
        _run_interactive_menu_connected(runner, web_url)


def _run_interactive_menu_connected(runner: _MenuLoop, web_url: str) -> None:
    try:
        client, status = runner.run(discover_and_connect(explicit_url=web_url or None))
    except UpdateClientError as exc:
        click.echo(f"无法连接本机 Web 更新中心：{exc}", err=True)
        if not web_url and exc.code in ("offline", "token_missing"):
            snap = read_local_offline_snapshot()
            _print_status_human(snap)
        sys.exit(exc.exit_code)

    proxy_url = ""
    try:
        while True:
            install = _as_dict(status.get("install"))
            ver = str(install.get("version") or "unknown")
            raw_ch = str(status.get("currentChannel") or install.get("channel") or "stable")
            ch = _channel_label(raw_ch)
            commit = str(status.get("currentCommit") or "")
            mode_str = (
                "受管 Linux"
                if install.get("installMode") == "managed"
                else str(install.get("installMode") or "unknown")
            )
            tx_str = _state_label(
                str(status.get("state") or ""),
                str(status.get("pendingAction") or ""),
                bool(status.get("cancelRequested")),
            )
            click.echo("")
            click.echo("xsgent 更新中心")
            click.echo(f"  当前运行：v{ver} · {ch}" + (f" · {commit[:12]}" if commit else ""))
            click.echo(f"  安装：{mode_str}；服务：{client.endpoint.base_url}")
            click.echo(f"  事务：{tx_str}；可回滚：{'是' if status.get('rollbackSafe') else '否'}")
            click.echo(f"  本次下载代理：{proxy_url or '自动（宿主机无凭据代理）'}")
            click.echo("  1. Stable 检查并安装")
            click.echo("  2. Preview 检查并安装")
            click.echo("  3. Source 检查并部署")
            click.echo("  4. 已安装版本 / 回滚")
            click.echo("  5. 查看 / 等待 / 取消当前事务")
            click.echo("  6. 设置本次代理")
            click.echo("  7. 退出")

            try:
                sel = click.prompt("请选择 [1-7]", default="7").strip()
            except (EOFError, KeyboardInterrupt):
                click.echo("")
                break

            try:
                if sel == "1":
                    _interactive_install_channel(runner, client, "stable", proxy_url)
                elif sel == "2":
                    _interactive_install_channel(runner, client, "preview", proxy_url)
                elif sel == "3":
                    _interactive_install_channel(runner, client, "source", proxy_url)
                elif sel == "4":
                    _interactive_versions_menu(runner, client)
                elif sel == "5":
                    _interactive_tx_menu(runner, client)
                elif sel == "6":
                    raw_proxy = click.prompt("输入回环代理地址（留空恢复自动）", default="")
                    proxy_url = validate_download_proxy(raw_proxy)
                    click.echo(f"本次下载代理已设为：{proxy_url or '自动'}")
                elif sel == "7":
                    break
                else:
                    click.echo("请输入 1–7。")
            except UpdateClientError as exc:
                click.echo(f"操作失败 [{exc.code}]：{exc}", err=True)
            # A successful update restarts the service, so this connection may
            # be obsolete. Observe again via a fresh proof, never replay a write.
            try:
                status = runner.run(client.call("update.status", {}))
            except UpdateClientError as exc:
                if exc.code not in ("offline", "disconnected", "closed", "timeout"):
                    raise
                endpoint_url = client.endpoint.base_url
                runner.run(client.close())
                try:
                    client, status = runner.run(discover_and_connect(explicit_url=endpoint_url))
                except UpdateClientError as reconnect:
                    click.echo(
                        f"重新连接失败：{reconnect}。请稍后重新运行 xsgent update。", err=True
                    )
                    break
    finally:
        runner.run(client.close())


@click.group("update", invoke_without_command=True)
@click.option(
    "--url", "web_url", default="", help="指定本机 Web 回环地址（如 http://127.0.0.1:5080）。"
)
@click.pass_context
def update_group(ctx: click.Context, web_url: str) -> None:
    """统一管理 xsgent 本机受管 Web 更新中心（0046）。"""
    ctx.ensure_object(dict)
    ctx.obj["web_url"] = web_url.strip()
    if ctx.invoked_subcommand is not None:
        return
    if _is_interactive_tty():
        _run_interactive_menu(web_url.strip())
    else:
        ctx.invoke(update_status_cmd, web_url=web_url.strip(), as_json=False)


@update_group.command("status")
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出状态。")
@click.pass_context
def update_status_cmd(ctx: click.Context, web_url: str, as_json: bool) -> None:
    """查看当前安装形态、更新事务与维护状态（Web 离线时降级为只读本地快照）。"""
    resolved_url = _resolve_url(ctx, web_url)

    async def _fetch() -> tuple[dict[str, Any], str]:
        client, status = await discover_and_connect(explicit_url=resolved_url or None)
        try:
            return status, client.endpoint.base_url
        finally:
            await client.close()

    try:
        data, service_url = _run_async(_fetch())
        data = {**data, "webOnline": True, "serviceUrl": service_url}
    except UpdateClientError as exc:
        if not resolved_url and exc.code in ("offline", "token_missing"):
            data = read_local_offline_snapshot()
            service_url = ""
        else:
            _emit_error(exc, as_json=as_json)
            sys.exit(exc.exit_code)

    if as_json:
        _emit_json(data)
    else:
        _print_status_human(data, service_url=service_url)


@update_group.command("branches")
@click.option(
    "--source",
    type=click.Choice(["github_api", "git_ls_remote"], case_sensitive=False),
    default="github_api",
    show_default=True,
    help="查询远端分支的途径（git_ls_remote 不占用 GitHub REST API 限额）。",
)
@click.option("--proxy", "proxy_url", default="", help="本次查询使用的无凭据回环代理地址。")
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出分支列表。")
@click.pass_context
def update_branches_cmd(
    ctx: click.Context,
    source: str,
    proxy_url: str,
    web_url: str,
    as_json: bool,
) -> None:
    """查询官方仓库可用于源码渠道更新的远端分支列表。"""
    resolved_url = _resolve_url(ctx, web_url)
    src = source.lower()
    try:
        norm_proxy = validate_download_proxy(proxy_url)

        async def _list() -> dict[str, Any]:
            client, _ = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                return await client.call(
                    "update.dev_branches", {"proxyUrl": norm_proxy, "source": src}
                )
            finally:
                await client.close()

        data = _run_async(_list())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(data)
        return
    branches = data.get("branches")
    if not isinstance(branches, list) or not branches:
        click.echo("未查询到可用远端分支。")
        return
    click.echo(f"远端分支（共 {len(branches)} 个，来源：{data.get('source', src)}）：")
    for item in branches:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        short_sha = str(item.get("shortSha") or str(item.get("sha") or "")[:7])
        click.echo(f"  - {name} @ {short_sha}")


@update_group.command("check")
@click.option(
    "--channel",
    type=click.Choice(["stable", "preview", "source"], case_sensitive=False),
    default="stable",
    show_default=True,
    help="检查的发布渠道。",
)
@click.option(
    "--branch", "branch", default="master", show_default=True, help="目标分支（仅 source）。"
)
@click.option(
    "--source",
    "check_source",
    type=click.Choice(["github_api", "git_ls_remote"], case_sensitive=False),
    default="github_api",
    show_default=True,
    help="源码分支检查途径（仅 source；git_ls_remote 不占 API 限额）。",
)
@click.option("--proxy", "proxy_url", default="", help="本次检查使用的无凭据回环代理地址。")
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出检查结果。")
@click.pass_context
def update_check_cmd(
    ctx: click.Context,
    channel: str,
    branch: str,
    check_source: str,
    proxy_url: str,
    web_url: str,
    as_json: bool,
) -> None:
    """检查目标渠道的最新候选（有更新返回 10，无更新返回 0）。"""
    resolved_url = _resolve_url(ctx, web_url)
    ch = channel.lower()
    br = branch.strip() or "master"
    src = check_source.lower()
    if ch != "source" and (br != "master" or src != "github_api"):
        exc = UpdateClientError(
            f"--channel {ch} 不接受 --branch 或 --source（仅 --channel source 可用）",
            code="invalid_argument",
            exit_code=2,
        )
        _emit_error(exc, as_json=as_json)
        sys.exit(2)
    try:
        norm_proxy = validate_download_proxy(proxy_url)

        async def _check() -> dict[str, Any]:
            client, _ = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                if ch == "source":
                    return await client.call(
                        "update.dev_check",
                        {"branch": br, "proxyUrl": norm_proxy, "source": src},
                    )
                return await client.call("update.check", {"channel": ch, "proxyUrl": norm_proxy})
            finally:
                await client.close()

        data = _run_async(_check())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    available, cand = _extract_check_candidate(ch, data)
    if as_json:
        _emit_json(data)
    else:
        if ch == "source":
            sha = str(cand.get("commit") or cand.get("sha") or "")
            cand_branch = str(cand.get("branch") or br)
            if available and sha:
                click.echo(f"发现新 Source 快照: {cand_branch} @ {sha[:12]}（未签名）")
            elif isinstance(data.get("gitDev"), dict) and not sha:
                behind = cand.get("behindCount")
                click.echo(
                    f"源码工作树落后提交数：{behind if behind is not None else '未知'}。"
                    "需要更新时请先停止 Web 服务，再手动同步；CLI 不会原地写入 Git。"
                )
            else:
                click.echo(f"当前已是最新 Source 快照（{cand_branch}，already current）")
        elif available:
            click.echo(
                f"发现 {_channel_label(ch)} 新版本: "
                f"v{cand.get('version', '')} ({cand.get('tag', '')})"
            )
        elif data.get("releaseFound") is False:
            click.echo(f"尚未找到可用的 {_channel_label(ch)} GitHub Release（仅查询，未安装）")
        else:
            install = _as_dict(data.get("install"))
            click.echo(f"当前已是最新 {_channel_label(ch)} 版本: v{install.get('version', '')}")
    sys.exit(EXIT_UPDATE_AVAILABLE if available else EXIT_OK)


@update_group.command("install")
@click.option(
    "--channel",
    type=click.Choice(["stable", "preview", "source"], case_sensitive=False),
    default="stable",
    show_default=True,
    help="更新渠道。",
)
@click.option("--tag", "target_tag", default="", help="目标发布 tag（仅 stable/preview）。")
@click.option(
    "--branch", "branch", default="master", show_default=True, help="目标分支（仅 source）。"
)
@click.option(
    "--source",
    "check_source",
    type=click.Choice(["github_api", "git_ls_remote"], case_sensitive=False),
    default="github_api",
    show_default=True,
    help="源码分支检查途径（仅 source；git_ls_remote 不占 API 限额）。",
)
@click.option("--sha", "target_sha", default="", help="目标 40 位完整提交 SHA（仅 source）。")
@click.option("--proxy", "proxy_url", default="", help="本次下载使用的无凭据回环代理地址。")
@click.option("--operation-id", "operation_id", default="", help="幂等操作 ID（8–128 字符）。")
@click.option("--wait", "do_wait", is_flag=True, help="提交后持续等待并核验最终切换结果。")
@click.option("--yes", "assume_yes", is_flag=True, help="非交互模式下确认提交。")
@click.option(
    "--allow-unverified-dev",
    is_flag=True,
    help="显式确认部署未经正式签名的 Source 快照（仅 --channel source）。",
)
@click.option(
    "--no-systemd",
    is_flag=True,
    help="已废弃：受管 RPC 模式拒绝此选项。",
)
@click.option("--timeout", "timeout_seconds", default=900.0, show_default=True, type=float)
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出结果。")
@click.pass_context
def update_install_cmd(
    ctx: click.Context,
    channel: str,
    target_tag: str,
    branch: str,
    check_source: str,
    target_sha: str,
    proxy_url: str,
    operation_id: str,
    do_wait: bool,
    assume_yes: bool,
    allow_unverified_dev: bool,
    no_systemd: bool,
    timeout_seconds: float,
    web_url: str,
    as_json: bool,
) -> None:
    """检查、确认并通过本机 Web 控制面提交更新安装或 Source 部署事务。"""
    if no_systemd:
        exc = UpdateClientError(_NO_SYSTEMD_ERROR, code="unsupported_option", exit_code=2)
        _emit_error(exc, as_json=as_json)
        sys.exit(2)

    ch = channel.lower()
    tag = target_tag.strip()
    br = branch.strip() or "master"
    src = check_source.lower()
    sha = target_sha.strip().lower()
    if ch != "source" and (br != "master" or src != "github_api"):
        exc = UpdateClientError(
            f"--channel {ch} 不接受 --branch 或 --source（仅 --channel source 可用）",
            code="invalid_argument",
            exit_code=2,
        )
        _emit_error(exc, as_json=as_json)
        sys.exit(2)
    if tag and sha:
        exc = UpdateClientError("--tag 与 --sha 不能同时指定", code="invalid_argument", exit_code=2)
        _emit_error(exc, as_json=as_json)
        sys.exit(2)
    if ch == "source" and tag:
        exc = UpdateClientError(
            "--channel source 不接受 --tag，请使用 --sha",
            code="invalid_argument",
            exit_code=2,
        )
        _emit_error(exc, as_json=as_json)
        sys.exit(2)
    if ch != "source" and sha:
        exc = UpdateClientError(
            f"--channel {ch} 不接受 --sha，请使用 --tag",
            code="invalid_argument",
            exit_code=2,
        )
        _emit_error(exc, as_json=as_json)
        sys.exit(2)
    if sha and not _SHA40_RE.fullmatch(sha):
        exc = UpdateClientError(
            "--sha 必须是 40 位完整小写十六进制提交 SHA",
            code="invalid_argument",
            exit_code=2,
        )
        _emit_error(exc, as_json=as_json)
        sys.exit(2)

    _require_mutation_capability(as_json=as_json)
    resolved_url = _resolve_url(ctx, web_url)
    interactive = _is_interactive_tty()

    try:
        op_id = validate_operation_id(operation_id)
        norm_proxy = validate_download_proxy(proxy_url)

        if not interactive and not assume_yes:
            raise UpdateClientError(
                "非交互模式提交写操作必须显式传入 --yes",
                code="confirmation_required",
                exit_code=2,
            )
        if ch == "source" and not interactive and not allow_unverified_dev:
            raise UpdateClientError(
                "部署未签名 Source 快照必须显式传入 --allow-unverified-dev（--yes 不会隐式授权）",
                code="risk_opt_in_required",
                exit_code=2,
            )

        async def _submit() -> tuple[dict[str, Any], dict[str, Any], str]:
            client, init_status = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                _require_can_mutate(init_status)
                endpoint_url = client.endpoint.base_url
                if ch == "source":
                    check_data = await client.call(
                        "update.dev_check",
                        {"branch": br, "proxyUrl": norm_proxy, "source": src},
                    )
                    available, cand = _extract_check_candidate("source", check_data)
                    cand_sha = str(cand.get("commit") or cand.get("sha") or "").lower()
                    cand_branch = str(cand.get("branch") or br)
                    if not available or not cand_sha:
                        return (
                            {"alreadyCurrent": True, "channel": "source", "check": check_data},
                            {},
                            endpoint_url,
                        )
                    if sha and sha != cand_sha:
                        raise UpdateClientError(
                            f"指定 --sha ({sha}) 与服务端当前校验候选 "
                            f"({cand_sha}) 不一致，已拒绝提交",
                            code="candidate_mismatch",
                            exit_code=2,
                        )
                    if (
                        interactive
                        and not assume_yes
                        and not click.confirm(
                            f"确认部署 Source 快照 {cand_branch} @ {cand_sha}？", default=False
                        )
                    ):
                        raise UpdateClientError("用户已取消", code="cancelled", exit_code=1)
                    if interactive and not allow_unverified_dev:
                        ans = click.prompt(
                            "警告：Source 未经正式签名，输入 YES 确认继续", default=""
                        )
                        if ans.strip() != "YES":
                            raise UpdateClientError(
                                "未确认风险提示，已取消", code="cancelled", exit_code=1
                            )
                    rev = int(check_data.get("stateRevision", init_status.get("stateRevision", 0)))
                    if not as_json:
                        click.echo(
                            f"提交 operationId={op_id} (source {cand_branch} @ {cand_sha[:12]})",
                            err=as_json,
                        )
                    resp = await client.call(
                        "update.dev_install",
                        {
                            "targetSha": cand_sha,
                            "branch": cand_branch,
                            "expectedRevision": rev,
                            "operationId": op_id,
                            "allowUnverifiedDev": True,
                            "proxyUrl": norm_proxy,
                        },
                        is_mutation=True,
                    )
                    if str(resp.get("operationId") or "") and str(resp["operationId"]) != op_id:
                        raise UpdateClientError(
                            "服务端返回的 operationId 与本次提交不一致",
                            code="request_unknown",
                            exit_code=26,
                        )
                    return resp, {"commit": cand_sha, "channel": "dev"}, endpoint_url

                check_data = await client.call(
                    "update.check", {"channel": ch, "proxyUrl": norm_proxy}
                )
                available, cand = _extract_check_candidate(ch, check_data)
                cand_tag = str(cand.get("tag") or "")
                cand_ver = str(cand.get("version") or "")
                cand_commit = str(cand.get("commit") or "")
                if not available or not cand_tag:
                    return (
                        {"alreadyCurrent": True, "channel": ch, "check": check_data},
                        {},
                        endpoint_url,
                    )
                if tag and tag != cand_tag:
                    raise UpdateClientError(
                        f"指定 --tag ({tag}) 与服务端已验签候选 ({cand_tag}) 不一致，已拒绝提交",
                        code="candidate_mismatch",
                        exit_code=2,
                    )
                if (
                    interactive
                    and not assume_yes
                    and not click.confirm(
                        f"确认安装 {_channel_label(ch)} v{cand_ver} ({cand_tag})？",
                        default=False,
                    )
                ):
                    raise UpdateClientError("用户已取消", code="cancelled", exit_code=1)
                rev = int(check_data.get("stateRevision", init_status.get("stateRevision", 0)))
                if not as_json:
                    click.echo(f"提交 operationId={op_id} ({ch} {cand_tag})", err=as_json)
                resp = await client.call(
                    "update.install",
                    {
                        "targetTag": cand_tag,
                        "channel": ch,
                        "expectedRevision": rev,
                        "operationId": op_id,
                        "proxyUrl": norm_proxy,
                    },
                    is_mutation=True,
                )
                if str(resp.get("operationId") or "") and str(resp["operationId"]) != op_id:
                    raise UpdateClientError(
                        "服务端返回的 operationId 与本次提交不一致",
                        code="request_unknown",
                        exit_code=26,
                    )
                return (
                    resp,
                    {"version": cand_ver, "commit": cand_commit, "channel": ch},
                    endpoint_url,
                )
            finally:
                await client.close()

        accepted, expected, endpoint_url = _run_async(_submit())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if accepted.get("alreadyCurrent"):
        if as_json:
            _emit_json(accepted)
        else:
            click.echo(f"{_channel_label(ch)} 当前已是最新版本，未提交事务。")
        sys.exit(EXIT_OK)

    if not do_wait:
        out = {
            **accepted,
            "accepted": True,
            "operationId": str(accepted.get("operationId") or op_id),
        }
        if as_json:
            _emit_json(out)
        else:
            click.echo(f"已受理更新事务：{out['operationId']}（未等待完成）")
        sys.exit(EXIT_OK)

    try:
        verdict = _run_async(
            wait_for_operation(
                operation_id=op_id,
                explicit_url=resolved_url or endpoint_url,
                expected_action="dev_install" if ch == "source" else "install",
                expected_target_version=expected.get("version", ""),
                expected_target_commit=expected.get("commit", ""),
                expected_channel=expected.get("channel", ""),
                timeout_seconds=timeout_seconds,
                on_status=_progress_printer(as_json=as_json),
            )
        )
    except KeyboardInterrupt:
        if as_json:
            _emit_json(
                {
                    "operationId": op_id,
                    "outcome": "interrupted_local_wait",
                    "exitCode": EXIT_INTERRUPTED,
                    "message": "已退出本地等待，后台更新事务未被取消",
                }
            )
        else:
            click.echo("\n已退出本地等待，后台更新事务未被取消。", err=True)
        sys.exit(EXIT_INTERRUPTED)
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(
            {
                "operationId": op_id,
                "outcome": verdict.outcome,
                "exitCode": verdict.exit_code,
                "message": verdict.message,
                "status": verdict.status,
            }
        )
    else:
        click.echo(f"[{verdict.outcome}] {verdict.message}")
    sys.exit(verdict.exit_code)


@update_group.command("rollback")
@click.option("--operation-id", "operation_id", default="", help="幂等操作 ID。")
@click.option("--wait", "do_wait", is_flag=True, help="提交后等待回滚完成并核验。")
@click.option("--yes", "assume_yes", is_flag=True, help="非交互模式下确认回滚。")
@click.option("--no-systemd", is_flag=True, help="已废弃：受管 RPC 模式拒绝此选项。")
@click.option("--timeout", "timeout_seconds", default=900.0, show_default=True, type=float)
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出结果。")
@click.pass_context
def update_rollback_cmd(
    ctx: click.Context,
    operation_id: str,
    do_wait: bool,
    assume_yes: bool,
    no_systemd: bool,
    timeout_seconds: float,
    web_url: str,
    as_json: bool,
) -> None:
    """回滚到上一已证明兼容的安全版本。"""
    if no_systemd:
        exc = UpdateClientError(_NO_SYSTEMD_ERROR, code="unsupported_option", exit_code=2)
        _emit_error(exc, as_json=as_json)
        sys.exit(2)

    _require_mutation_capability(as_json=as_json)
    resolved_url = _resolve_url(ctx, web_url)
    interactive = _is_interactive_tty()

    try:
        op_id = validate_operation_id(operation_id)
        if not interactive and not assume_yes:
            raise UpdateClientError(
                "非交互模式执行回滚必须显式传入 --yes",
                code="confirmation_required",
                exit_code=2,
            )

        async def _submit() -> tuple[dict[str, Any], str]:
            client, status = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                _require_can_mutate(status)
                if not (status.get("hasPrevious") and status.get("rollbackSafe")):
                    raise UpdateClientError(
                        "当前没有满足安全回滚条件的上一个版本",
                        code="rollback_unsafe",
                        exit_code=1,
                    )
                if (
                    interactive
                    and not assume_yes
                    and not click.confirm("确认回滚到上一安全版本？", default=False)
                ):
                    raise UpdateClientError("用户已取消", code="cancelled", exit_code=1)
                rev = int(status.get("stateRevision", 0))
                if not as_json:
                    click.echo(f"提交回滚 operationId={op_id}", err=as_json)
                resp = await client.call(
                    "update.rollback",
                    {"expectedRevision": rev, "operationId": op_id},
                    is_mutation=True,
                )
                return resp, client.endpoint.base_url
            finally:
                await client.close()

        accepted, endpoint_url = _run_async(_submit())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if not do_wait:
        out = {
            **accepted,
            "accepted": True,
            "operationId": str(accepted.get("operationId") or op_id),
        }
        if as_json:
            _emit_json(out)
        else:
            click.echo(f"已受理回滚事务：{out['operationId']}（未等待完成）")
        sys.exit(EXIT_OK)

    try:
        verdict = _run_async(
            wait_for_operation(
                operation_id=op_id,
                explicit_url=resolved_url or endpoint_url,
                expected_action="rollback",
                timeout_seconds=timeout_seconds,
                on_status=_progress_printer(as_json=as_json),
            )
        )
    except KeyboardInterrupt:
        sys.exit(EXIT_INTERRUPTED)
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(
            {
                "operationId": op_id,
                "outcome": verdict.outcome,
                "exitCode": verdict.exit_code,
                "message": verdict.message,
                "status": verdict.status,
            }
        )
    else:
        click.echo(f"[{verdict.outcome}] {verdict.message}")
    sys.exit(verdict.exit_code)


@update_group.command("switch")
@click.option("--dir", "target_dir", required=True, help="服务端已枚举的目标版本目录名。")
@click.option("--allow-incompatible", is_flag=True, help="显式确认切换到未证明兼容的版本。")
@click.option("--operation-id", "operation_id", default="", help="幂等操作 ID。")
@click.option("--wait", "do_wait", is_flag=True, help="提交后等待切换完成并核验。")
@click.option("--yes", "assume_yes", is_flag=True, help="非交互模式下确认切换。")
@click.option("--timeout", "timeout_seconds", default=900.0, show_default=True, type=float)
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出结果。")
@click.pass_context
def update_switch_cmd(
    ctx: click.Context,
    target_dir: str,
    allow_incompatible: bool,
    operation_id: str,
    do_wait: bool,
    assume_yes: bool,
    timeout_seconds: float,
    web_url: str,
    as_json: bool,
) -> None:
    """切换到已安装的指定版本目录（仅接受服务端枚举的目录名）。"""
    _require_mutation_capability(as_json=as_json)
    resolved_url = _resolve_url(ctx, web_url)
    interactive = _is_interactive_tty()
    cleaned_dir = target_dir.strip()

    try:
        op_id = validate_operation_id(operation_id)
        if not interactive and not assume_yes:
            raise UpdateClientError(
                "非交互模式执行切换必须显式传入 --yes",
                code="confirmation_required",
                exit_code=2,
            )

        async def _submit() -> tuple[dict[str, Any], str]:
            client, status = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                _require_can_mutate(status)
                versions = status.get("installedVersions")
                matched: dict[str, Any] | None = None
                if isinstance(versions, list):
                    for item in versions:
                        if isinstance(item, dict) and item.get("dir") == cleaned_dir:
                            matched = item
                            break
                if matched is None:
                    raise UpdateClientError(
                        f"未知或不可切换的版本目录：{cleaned_dir}"
                        "（仅接受服务端 installedVersions 枚举项）",
                        code="invalid_target",
                        exit_code=2,
                    )
                if matched.get("isCurrent"):
                    raise UpdateClientError(
                        "目标目录即为当前运行版本", code="already_current", exit_code=1
                    )
                needs_incompat = not bool(matched.get("switchSafe"))
                effective_incompat = allow_incompatible
                if needs_incompat and not effective_incompat:
                    if not interactive:
                        raise UpdateClientError(
                            "目标版本未证明数据向后兼容，必须显式传入 --allow-incompatible",
                            code="incompatible_data",
                            exit_code=2,
                        )
                    ans = click.prompt(
                        "警告：目标版本未证明数据兼容，输入 YES 确认继续", default=""
                    )
                    if ans.strip() != "YES":
                        raise UpdateClientError(
                            "未确认不兼容风险，已取消", code="cancelled", exit_code=1
                        )
                    effective_incompat = True
                elif (
                    interactive
                    and not assume_yes
                    and not click.confirm(f"确认切换到版本目录 {cleaned_dir}？", default=False)
                ):
                    raise UpdateClientError("用户已取消", code="cancelled", exit_code=1)
                rev = int(status.get("stateRevision", 0))
                if not as_json:
                    click.echo(f"提交切换 operationId={op_id} -> {cleaned_dir}", err=as_json)
                resp = await client.call(
                    "update.switch",
                    {
                        "targetDir": cleaned_dir,
                        "expectedRevision": rev,
                        "operationId": op_id,
                        "allowIncompatible": effective_incompat,
                    },
                    is_mutation=True,
                )
                return resp, client.endpoint.base_url
            finally:
                await client.close()

        accepted, endpoint_url = _run_async(_submit())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if not do_wait:
        out = {
            **accepted,
            "accepted": True,
            "operationId": str(accepted.get("operationId") or op_id),
            "targetDir": cleaned_dir,
        }
        if as_json:
            _emit_json(out)
        else:
            click.echo(f"已受理切换事务：{out['operationId']} -> {cleaned_dir}")
        sys.exit(EXIT_OK)

    try:
        verdict = _run_async(
            wait_for_operation(
                operation_id=op_id,
                explicit_url=resolved_url or endpoint_url,
                expected_action="switch",
                expected_target_dir=cleaned_dir,
                timeout_seconds=timeout_seconds,
                on_status=_progress_printer(as_json=as_json),
            )
        )
    except KeyboardInterrupt:
        sys.exit(EXIT_INTERRUPTED)
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(
            {
                "operationId": op_id,
                "outcome": verdict.outcome,
                "exitCode": verdict.exit_code,
                "message": verdict.message,
                "status": verdict.status,
            }
        )
    else:
        click.echo(f"[{verdict.outcome}] {verdict.message}")
    sys.exit(verdict.exit_code)


@update_group.command("wait")
@click.option("--operation-id", "operation_id", default="", help="要观察的事务 operationId。")
@click.option("--timeout", "timeout_seconds", default=900.0, show_default=True, type=float)
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出终态。")
@click.pass_context
def update_wait_cmd(
    ctx: click.Context,
    operation_id: str,
    timeout_seconds: float,
    web_url: str,
    as_json: bool,
) -> None:
    """观察当前或指定 operationId 的更新事务直至进入终态（Ctrl+C 与超时均不取消事务）。"""
    resolved_url = _resolve_url(ctx, web_url)
    try:

        async def _observe():
            client, status = await discover_and_connect(explicit_url=resolved_url or None)
            target_op = operation_id.strip() or str(status.get("operationId") or "")
            return await wait_for_operation(
                operation_id=target_op,
                explicit_url=resolved_url or client.endpoint.base_url,
                timeout_seconds=timeout_seconds,
                client=client,
                on_status=_progress_printer(as_json=as_json),
            ), target_op

        verdict, target_op = _run_async(_observe())
    except KeyboardInterrupt:
        if as_json:
            _emit_json(
                {
                    "operationId": operation_id.strip(),
                    "outcome": "interrupted_local_wait",
                    "exitCode": EXIT_INTERRUPTED,
                    "message": "已退出本地等待，后台事务未被取消",
                }
            )
        else:
            click.echo("\n已退出本地等待，后台事务未被取消。", err=True)
        sys.exit(EXIT_INTERRUPTED)
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(
            {
                "operationId": target_op,
                "outcome": verdict.outcome,
                "exitCode": verdict.exit_code,
                "message": verdict.message,
                "status": verdict.status,
            }
        )
    else:
        click.echo(f"[{verdict.outcome}] {verdict.message}")
    sys.exit(verdict.exit_code)


@update_group.command("cancel")
@click.option("--operation-id", "operation_id", default="", help="被取消的当前事务 operationId。")
@click.option("--yes", "assume_yes", is_flag=True, help="非交互模式下确认取消。")
@click.option("--url", "web_url", default="", help="指定本机 Web 回环地址。")
@click.option("--json", "as_json", is_flag=True, help="以单个 JSON 对象输出取消结果。")
@click.pass_context
def update_cancel_cmd(
    ctx: click.Context,
    operation_id: str,
    assume_yes: bool,
    web_url: str,
    as_json: bool,
) -> None:
    """向当前处于可取消阶段的更新事务发送取消意图。"""
    _require_mutation_capability(as_json=as_json)
    resolved_url = _resolve_url(ctx, web_url)
    interactive = _is_interactive_tty()

    try:
        if not interactive and not assume_yes:
            raise UpdateClientError(
                "非交互模式执行取消必须显式传入 --yes",
                code="confirmation_required",
                exit_code=2,
            )

        async def _cancel() -> dict[str, Any]:
            client, status = await discover_and_connect(explicit_url=resolved_url or None)
            try:
                cur_op = str(status.get("operationId") or "")
                state = str(status.get("state") or "")
                req_op = operation_id.strip() or cur_op
                is_active = bool(status.get("pendingAction")) or state in ACTIVE_UPDATE_STATES
                if not cur_op or not is_active:
                    raise UpdateClientError(
                        "当前没有进行中的更新事务可取消", code="not_active", exit_code=1
                    )
                if req_op != cur_op:
                    raise UpdateClientError(
                        f"指定的 operationId ({req_op}) 与当前活跃事务 ({cur_op}) 不匹配",
                        code="operation_mismatch",
                        exit_code=2,
                    )
                if state in NON_CANCELLABLE_STATES:
                    raise UpdateClientError(
                        f"更新已进入不可取消阶段（{state}）",
                        code="cannot_cancel",
                        exit_code=20,
                    )
                if (
                    interactive
                    and not assume_yes
                    and not click.confirm(f"确认请求取消更新事务 {cur_op}？", default=False)
                ):
                    raise UpdateClientError("用户已取消", code="cancelled", exit_code=1)
                rev = int(status.get("stateRevision", 0))
                return await client.call(
                    "update.cancel",
                    {"expectedRevision": rev, "operationId": cur_op},
                    is_mutation=True,
                )
            finally:
                await client.close()

        resp = _run_async(_cancel())
    except UpdateClientError as exc:
        _emit_error(exc, as_json=as_json)
        sys.exit(exc.exit_code)

    if as_json:
        _emit_json(resp)
    else:
        click.echo(f"已提交取消意图：operationId={resp.get('operationId', '')}")
    sys.exit(EXIT_OK)
