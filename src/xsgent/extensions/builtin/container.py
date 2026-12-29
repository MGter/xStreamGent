"""container 内置插件：受控的 Docker Compose 本地服务编排工具（设计 0022 P2）。

启用方式（~/.xsgent/config.toml）::

    [plugins.container]
    docker = "docker"                       # 可选，默认在 PATH 里找 docker
    compose_file = "docker-compose.yml"     # 可选，显式指定 compose 文件
    allowed_services = ["app", "db"]        # 可选，限制可操作的服务白名单
    timeout = 60                            # 可选，单次命令超时秒数

安全硬红线（对照 0022 §6.2）：
- 任何 ``compose_up`` / ``compose_exec`` 执行前，必须先通过 ``docker compose config --format json``
  获取**生效配置**并校验，以下任一风险直接拒绝执行：
  1. ``privileged: true``
  2. 挂载 ``/var/run/docker.sock``（或任何 ``docker.sock``）
  3. 挂载工作区之外的宿主机路径（如 ``/``、``/etc``、``/root``、``/var`` 等）
  4. 非空 ``cap_add`` 或 ``devices``
  5. ``network_mode: host`` / ``pid: host`` / ``ipc: host``
- 所有命令使用固定 argv 数组，绝不拼接 shell 字符串；
- 仅在配置里启用插件后才注册工具，默认零 schema 污染。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from xsgent.agent.tools import (
    Tool,
    ToolContext,
    ToolError,
    read_process_streams_bounded,
    spawn_options,
    terminate_process_tree,
)
from xsgent.extensions.api import PluginContext, PluginContribution, PluginError

DEFAULT_DOCKER = "docker"
DEFAULT_TIMEOUT_SECONDS = 60.0
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

INSTALL_HINT = (
    "没有找到 docker 可执行文件。请先安装 Docker Desktop 或 Docker Engine（含 compose v2），"
    '或在 [plugins.container] 中通过 docker = "/路径/docker" 指定。'
)

PROMPT_NOTE = """\
Container orchestration (plugin `container`): use `compose_status`, `compose_logs`, `compose_up`,
`compose_down`, and `compose_exec` instead of running raw docker compose shell commands.
Effective compose config is validated before mutating or executing commands (blocking privileged
containers, docker.sock mounts, out-of-workspace host binds, cap_add, devices, and host
namespaces)."""


class ServiceStatus(BaseModel):
    """容器服务状态摘要（独立领域模型）。"""

    service: str
    name: str = ""
    state: str = "unknown"
    health: str = ""
    ports: list[str] = Field(default_factory=list)
    exit_code: int | None = None


def _is_path_within(candidate: Path, workspace_root: Path) -> bool:
    try:
        candidate.resolve().relative_to(workspace_root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _extract_volume_source(entry: Any) -> tuple[str | None, str | None]:
    """返回 ``(volume_type, source_str)``；无法识别时返回 ``(None, None)``。"""
    if isinstance(entry, dict):
        vol_type = str(entry.get("type") or "").lower() or None
        src = entry.get("source")
        return vol_type, str(src) if isinstance(src, str) and src else None
    if isinstance(entry, str):
        parts = entry.split(":")
        if len(parts) >= 2:
            src = parts[0].strip()
            vol_type = "bind" if (src.startswith(("/", ".", "~")) or "\\" in src) else "volume"
            return vol_type, src
    return None, None


def validate_compose_config(config_data: dict[str, Any], workspace_root: Path) -> list[str]:
    """对 ``docker compose config --format json`` 生效配置执行安全红线校验，返回违规列表。"""
    violations: list[str] = []
    services = config_data.get("services")
    if not isinstance(services, dict):
        return ["生效的 compose 配置缺少 services 对象"]

    root_resolved = workspace_root.resolve()
    for service_name, raw_cfg in services.items():
        if not isinstance(raw_cfg, dict):
            continue
        if raw_cfg.get("privileged") is True:
            violations.append(f"服务 `{service_name}` 启用了 privileged: true（禁止）")

        for field_name in ("network_mode", "pid", "ipc"):
            val = raw_cfg.get(field_name)
            if isinstance(val, str) and val.strip().lower() == "host":
                violations.append(f"服务 `{service_name}` 设置了 {field_name}: host（禁止）")

        cap_add = raw_cfg.get("cap_add")
        if isinstance(cap_add, list) and len(cap_add) > 0:
            violations.append(
                f"服务 `{service_name}` 包含 cap_add"
                f"（{', '.join(str(c) for c in cap_add)}），禁止提权能力"
            )

        devices = raw_cfg.get("devices")
        if isinstance(devices, list) and len(devices) > 0:
            violations.append(f"服务 `{service_name}` 挂载了宿主机 devices（禁止）")

        volumes = raw_cfg.get("volumes")
        if isinstance(volumes, list):
            for entry in volumes:
                vol_type, source = _extract_volume_source(entry)
                if not source:
                    continue
                lowered = source.lower()
                if "docker.sock" in lowered:
                    violations.append(
                        f"服务 `{service_name}` 挂载了 Docker socket（{source}），禁止容器逃逸面"
                    )
                    continue
                is_host_path = (
                    vol_type == "bind"
                    or source.startswith(("/", ".", "~"))
                    or (len(source) >= 2 and source[1] == ":")
                )
                if is_host_path:
                    src_path = Path(source).expanduser()
                    if not src_path.is_absolute():
                        src_path = root_resolved / src_path
                    if not _is_path_within(src_path, root_resolved):
                        violations.append(
                            f"服务 `{service_name}` 挂载了工作区之外的宿主机路径：{source}"
                        )
    return violations


def parse_compose_ps_json(stdout: str) -> list[ServiceStatus]:
    """解析 ``docker compose ps --format json`` 输出（兼容 JSON 数组或 NDJSON）。"""
    text = stdout.strip()
    if not text:
        return []
    records: list[dict[str, Any]] = []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                records = [r for r in parsed if isinstance(r, dict)]
        except json.JSONDecodeError:
            records = []
    else:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)

    statuses: list[ServiceStatus] = []
    for rec in records:
        ports_raw = rec.get("Publishers") or rec.get("Ports") or []
        ports: list[str] = []
        if isinstance(ports_raw, list):
            for p in ports_raw:
                if isinstance(p, dict) and p.get("PublishedPort"):
                    ports.append(f"{p.get('PublishedPort')}->{p.get('TargetPort')}")
                elif isinstance(p, str) and p:
                    ports.append(p)
        elif isinstance(ports_raw, str) and ports_raw.strip():
            ports.append(ports_raw.strip())
        exit_raw = rec.get("ExitCode")
        statuses.append(
            ServiceStatus(
                service=str(rec.get("Service") or rec.get("Name") or "<unknown>"),
                name=str(rec.get("Name") or ""),
                state=str(rec.get("State") or "unknown"),
                health=str(rec.get("Health") or ""),
                ports=ports,
                exit_code=int(exit_raw) if isinstance(exit_raw, int) else None,
            )
        )
    return statuses


def format_service_statuses(statuses: list[ServiceStatus]) -> str:
    """把 ServiceStatus 列表渲染为简洁可读的文本摘要。"""
    if not statuses:
        return "当前没有运行中的 Compose 服务。"
    lines = [f"Compose 服务状态（共 {len(statuses)} 个）："]
    for item in statuses:
        health = f" ({item.health})" if item.health else ""
        ports = f"  ports={', '.join(item.ports)}" if item.ports else ""
        lines.append(f"  - {item.service}: {item.state}{health}{ports}")
    return "\n".join(lines)


async def run_process(
    argv: list[str], cwd: Path, timeout: float
) -> tuple[int, bytes, bytes]:
    """执行 docker compose 子进程（无 shell）。"""
    from xsgent.agent.process_environment import build_launcher_env

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=build_launcher_env(profile="container"),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **spawn_options(),
        )
    except FileNotFoundError as exc:
        raise ToolError(INSTALL_HINT) from exc
    except OSError as exc:
        raise ToolError(f"无法启动 docker：{exc}") from exc
    try:
        stdout, stderr, truncated = await read_process_streams_bounded(process, timeout=timeout)
    except TimeoutError as exc:
        await terminate_process_tree(process)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5)
        raise ToolError(f"docker compose 超过 {timeout:g} 秒未完成，已终止。") from exc
    except BaseException:
        await terminate_process_tree(process)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5)
        raise
    if truncated:
        raise ToolError("命令输出超过上限，执行结果不完整；请检查实际状态后再操作。")
    return process.returncode or 0, stdout, stderr


class ComposeStatusArgs(BaseModel):
    """查看当前项目的 Docker Compose 服务状态。"""

    service: str | None = Field(default=None, description="可选：只查看指定服务")


class ComposeLogsArgs(BaseModel):
    """读取 Docker Compose 服务日志（受控尾行数）。"""

    service: str | None = Field(default=None, description="可选：只查看指定服务日志")
    tail: int = Field(default=100, ge=1, le=500, description="返回最近多少行日志")
    since: str | None = Field(default=None, description="可选：时间窗口，如 10m、1h")


class ComposeUpArgs(BaseModel):
    """启动 Docker Compose 服务（先校验生效配置安全红线）。"""

    services: list[str] | None = Field(default=None, description="可选：仅启动指定服务列表")


class ComposeDownArgs(BaseModel):
    """停止并移除当前项目的 Docker Compose 容器（默认不删除数据卷）。"""

    remove_orphans: bool = Field(default=False, description="是否一并清理孤儿容器")


class ComposeExecArgs(BaseModel):
    """在已运行的 Compose 服务容器中执行受控命令（固定 argv 数组，不走 shell）。"""

    service: str = Field(description="目标服务名")
    argv: list[str] = Field(min_length=1, description="要执行的命令参数数组（如 ['pytest', '-q']）")


class ContainerTools:
    """持有 docker compose 配置与安全校验逻辑。"""

    def __init__(
        self,
        *,
        docker: str = DEFAULT_DOCKER,
        compose_file: str | None = None,
        allowed_services: tuple[str, ...] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.docker = docker
        self.compose_file = compose_file
        self.allowed_services = allowed_services
        self.timeout = timeout

    def _executable(self) -> str:
        found = shutil.which(self.docker)
        if found is None:
            raise ToolError(INSTALL_HINT)
        return found

    def _base_argv(self, context: ToolContext) -> list[str]:
        argv = [self._executable(), "compose"]
        if self.compose_file:
            resolved = context.resolve_path(self.compose_file)
            argv.extend(["-f", str(resolved)])
        return argv

    def _check_service_name(self, service: str) -> str:
        clean = service.strip()
        if not _SERVICE_NAME_RE.fullmatch(clean):
            raise ToolError(f"非法的服务名：{service!r}")
        if self.allowed_services and clean not in self.allowed_services:
            raise ToolError(
                f"服务 `{clean}` 不在 [plugins.container].allowed_services 白名单内"
                f"（允许：{', '.join(self.allowed_services)}）"
            )
        return clean

    async def _validate_effective_config(self, context: ToolContext) -> None:
        argv = [*self._base_argv(context), "config", "--format", "json"]
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        if code != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise ToolError(f"读取生效的 compose 配置失败（退出码 {code}）：{err[-1000:]}")
        try:
            data = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            raise ToolError(f"无法解析 docker compose config JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ToolError("docker compose config 输出不是 JSON 对象")
        violations = validate_compose_config(data, context.root)
        if violations:
            raise ToolError(
                "Docker Compose 生效配置未通过安全校验，已拒绝执行：\n"
                + "\n".join(f"  - {v}" for v in violations)
            )

    async def status(self, args: ComposeStatusArgs, context: ToolContext) -> str:
        argv = [*self._base_argv(context), "ps", "--format", "json"]
        if args.service:
            argv.append(self._check_service_name(args.service))
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        if code != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise ToolError(f"compose ps 失败（退出码 {code}）：{err[-1000:]}")
        statuses = parse_compose_ps_json(stdout.decode("utf-8", errors="replace"))
        return format_service_statuses(statuses)

    async def logs(self, args: ComposeLogsArgs, context: ToolContext) -> str:
        argv = [*self._base_argv(context), "logs", "--no-color", "--tail", str(args.tail)]
        if args.since:
            if not re.fullmatch(r"[A-Za-z0-9:T.+-]{1,32}", args.since.strip()):
                raise ToolError(f"非法的 since 参数：{args.since!r}")
            argv.extend(["--since", args.since.strip()])
        if args.service:
            argv.append(self._check_service_name(args.service))
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        if code != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise ToolError(f"compose logs 失败（退出码 {code}）：{err[-1000:]}")
        text = stdout.decode("utf-8", errors="replace").strip()
        return text[-8000:] if text else "（无日志输出）"

    async def up(self, args: ComposeUpArgs, context: ToolContext) -> str:
        await self._validate_effective_config(context)
        argv = [*self._base_argv(context), "up", "-d"]
        if args.services:
            argv.extend(self._check_service_name(s) for s in args.services)
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        if code != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise ToolError(f"compose up 失败（退出码 {code}）：{err[-1500:]}")
        out = (stdout or stderr).decode("utf-8", errors="replace").strip()
        return out or "Compose 服务已启动。"

    async def down(self, args: ComposeDownArgs, context: ToolContext) -> str:
        argv = [*self._base_argv(context), "down"]
        if args.remove_orphans:
            argv.append("--remove-orphans")
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        if code != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise ToolError(f"compose down 失败（退出码 {code}）：{err[-1500:]}")
        out = (stdout or stderr).decode("utf-8", errors="replace").strip()
        return out or "Compose 服务已停止。"

    async def exec_cmd(self, args: ComposeExecArgs, context: ToolContext) -> str:
        service = self._check_service_name(args.service)
        await self._validate_effective_config(context)
        argv = [*self._base_argv(context), "exec", "-T", service, *args.argv]
        code, stdout, stderr = await run_process(argv, context.root, self.timeout)
        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if code != 0:
            raise ToolError(
                f"compose exec 失败（退出码 {code}）：{(err or out)[-1500:] or '无输出'}"
            )
        return (out or err or "（命令已执行，无输出）")[-8000:]


class ContainerPlugin:
    """内置 Docker Compose 受控编排插件（仅在 [plugins.container] 启用时注册）。"""

    name = "container"
    description = "Docker Compose 受控本地服务编排与安全校验"

    def activate(self, ctx: PluginContext) -> PluginContribution:
        ctx.reject_unknown({"docker", "compose_file", "allowed_services", "timeout"})
        docker = ctx.option("docker", str, DEFAULT_DOCKER)
        compose_file = ctx.option("compose_file", str, None)
        timeout = ctx.option("timeout", float, DEFAULT_TIMEOUT_SECONDS)
        assert isinstance(docker, str) and isinstance(timeout, float)
        if not docker.strip():
            raise PluginError("plugins.container.docker 必须是非空字符串")
        if isinstance(compose_file, str) and not compose_file.strip():
            raise PluginError("plugins.container.compose_file 必须是非空字符串")
        if timeout <= 0:
            raise PluginError("plugins.container.timeout 必须是正数")
        raw_allowed = ctx.options.get("allowed_services", [])
        if not isinstance(raw_allowed, list) or not all(
            isinstance(s, str) and _SERVICE_NAME_RE.fullmatch(s.strip()) for s in raw_allowed
        ):
            raise PluginError("plugins.container.allowed_services 必须是合法服务名数组")

        tools = ContainerTools(
            docker=docker.strip(),
            compose_file=compose_file.strip() if isinstance(compose_file, str) else None,
            allowed_services=tuple(s.strip() for s in raw_allowed),
            timeout=timeout,
        )
        found = shutil.which(tools.docker)
        status = (
            f"docker：{found}"
            if found
            else f"docker：未找到 {tools.docker}（工具调用时会提示安装）"
        )
        return PluginContribution(
            tools=(
                Tool(
                    name="compose_status",
                    description="查看当前项目的 Docker Compose 服务状态摘要（只读）。",
                    args_model=ComposeStatusArgs,
                    handler=tools.status,
                    read_only=True,
                ),
                Tool(
                    name="compose_logs",
                    description="读取指定 Docker Compose 服务的最近日志（只读，限制尾行数）。",
                    args_model=ComposeLogsArgs,
                    handler=tools.logs,
                    read_only=True,
                ),
                Tool(
                    name="compose_up",
                    description=(
                        "启动 Docker Compose 服务；启动前自动校验生效配置安全红线"
                        "（拒绝 privileged、docker.sock、工作区外宿主机挂载与 host 命名空间）。"
                    ),
                    args_model=ComposeUpArgs,
                    handler=tools.up,
                    read_only=False,
                ),
                Tool(
                    name="compose_down",
                    description="停止并移除当前项目的 Docker Compose 容器（默认保留数据卷）。",
                    args_model=ComposeDownArgs,
                    handler=tools.down,
                    read_only=False,
                ),
                Tool(
                    name="compose_exec",
                    description="在运行中的 Compose 服务容器中执行受控 argv 命令（不走 shell）。",
                    args_model=ComposeExecArgs,
                    handler=tools.exec_cmd,
                    read_only=False,
                ),
            ),
            prompt_notes=(PROMPT_NOTE,),
            summary=(status,),
        )
