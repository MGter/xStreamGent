"""Web 服务监听绑定与来源 IP 访问控制（黑白名单 / 内网模式）。

配置持久化到 ``~/.xsgent/web-network.json``（权限 ``0600``，原子写盘）：
- **绑定地址（bind_mode / bind_hosts）**：默认 ``loopback``（仅 ``127.0.0.1``），
  可在设置页切到 ``all``（``0.0.0.0``）或 ``custom``（指定一个或多个 IP）；修改后重启 Web 服务生效。
- **来源 IP 访问控制（ip_mode / allowlist / blocklist）**：保存后立即热生效，无需重启；
  在令牌认证之前于 ASGI 中间件拦截 HTTP 与 WebSocket 握手。
"""

from __future__ import annotations

import contextlib
import dataclasses
import ipaddress
import json
import os
import re
import socket
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from xsgent.paths import xsgent_home

BindMode = Literal["loopback", "all", "custom"]
IpMode = Literal["any", "private", "allowlist"]

BIND_MODES: tuple[BindMode, ...] = ("loopback", "all", "custom")
IP_MODES: tuple[IpMode, ...] = ("any", "private", "allowlist")
DEFAULT_LOOPBACK = "127.0.0.1"
_TAILSCALE_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_SPLIT_RE = re.compile(r"[\s,;]+")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclasses.dataclass(frozen=True)
class WebNetworkConfig:
    """Web 监听地址与来源 IP 访问控制配置。"""

    bind_mode: BindMode = "loopback"
    bind_hosts: tuple[str, ...] = (DEFAULT_LOOPBACK,)
    ip_mode: IpMode = "any"
    allowlist: tuple[str, ...] = ()
    blocklist: tuple[str, ...] = ()
    always_allow_loopback: bool = True
    trust_proxy_headers: bool = False

    def effective_bind_hosts(self, *, ensure_loopback: bool = False) -> tuple[str, ...]:
        """解析实际要绑定的监听地址列表。

        ``ensure_loopback=True`` 供桌面壳使用：当用户指定了某个局域网/Tailscale IP 时，
        仍额外保留 ``127.0.0.1``，避免桌面托盘健康探测或本机浏览器失联。
        """
        if self.bind_mode == "all":
            return ("0.0.0.0",)
        if self.bind_mode == "custom":
            hosts = tuple(dict.fromkeys(self.bind_hosts)) or (DEFAULT_LOOPBACK,)
            if ensure_loopback and not any(_covers_loopback(h) for h in hosts):
                return (DEFAULT_LOOPBACK, *hosts)
            return hosts
        return (DEFAULT_LOOPBACK,)

    def to_storage(self) -> dict[str, Any]:
        return {
            "bind_mode": self.bind_mode,
            "bind_hosts": list(self.bind_hosts),
            "ip_mode": self.ip_mode,
            "allowlist": list(self.allowlist),
            "blocklist": list(self.blocklist),
            "always_allow_loopback": self.always_allow_loopback,
            "trust_proxy_headers": self.trust_proxy_headers,
        }

    def to_payload(
        self,
        *,
        active_hosts: Sequence[str] = (),
        active_port: int | None = None,
        client_ip: str = "",
        local_ips: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        active = tuple(dict.fromkeys(active_hosts))
        desired = self.effective_bind_hosts()
        restart_required = bool(active) and (
            _normalize_host_set(active) != _normalize_host_set(desired)
        )
        return {
            "bindMode": self.bind_mode,
            "bindHosts": list(self.bind_hosts),
            "ipMode": self.ip_mode,
            "allowlist": list(self.allowlist),
            "blocklist": list(self.blocklist),
            "alwaysAllowLoopback": self.always_allow_loopback,
            "trustProxyHeaders": self.trust_proxy_headers,
            "effectiveHosts": list(desired),
            "activeHosts": list(active),
            "activePort": active_port,
            "clientIp": client_ip,
            "localIps": list(local_ips) if local_ips is not None else detect_local_ips(),
            "restartRequired": restart_required,
        }


@dataclasses.dataclass(frozen=True)
class IpDecision:
    """单次来源 IP 访问判定结果。"""

    allowed: bool
    reason: str
    normalized_ip: str = ""


def network_config_path(home: Path | None = None) -> Path:
    return (home if home is not None else xsgent_home()) / "web-network.json"


def _unwrap_ip(raw: str) -> IPAddress | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    # 去掉 IPv6 scope zone（如 fe80::1%eth0）
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _covers_loopback(host: str) -> bool:
    if host in ("0.0.0.0", "::", "localhost"):
        return True
    addr = _unwrap_ip(host)
    return bool(addr is not None and addr.is_loopback)


def _normalize_host_set(hosts: Sequence[str]) -> set[str]:
    normalized: set[str] = set()
    for item in hosts:
        text = item.strip()
        if not text:
            continue
        if text.lower() == "localhost":
            normalized.add(DEFAULT_LOOPBACK)
        else:
            addr = _unwrap_ip(text)
            normalized.add(str(addr) if addr is not None else text)
    return normalized


def _split_entries(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[str] = []
        for line in raw.splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            items.extend(part for part in _SPLIT_RE.split(clean) if part)
        return items
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError("IP 规则项必须是字符串")
            items.extend(_split_entries(entry))
        return items
    raise ValueError("IP 列表必须是换行/逗号分隔的文本或字符串数组")


def parse_bind_hosts(raw: Any) -> tuple[str, ...]:
    """校验并规范化自定义绑定 IP 列表。"""
    entries = _split_entries(raw)
    result: list[str] = []
    for item in entries:
        if item.lower() == "localhost":
            canonical = DEFAULT_LOOPBACK
        else:
            addr = _unwrap_ip(item)
            if addr is None:
                raise ValueError(
                    f"绑定 IP 不合法：{item}（请填写 IPv4/IPv6 地址，如 127.0.0.1、0.0.0.0）"
                )
            canonical = str(addr)
        if canonical not in result:
            result.append(canonical)
    return tuple(result)


def parse_ip_rules(raw: Any, label: str) -> tuple[str, ...]:
    """校验并规范化 IP / CIDR 规则列表（支持单 IP 与 CIDR 网段）。"""
    entries = _split_entries(raw)
    result: list[str] = []
    for item in entries:
        text = item.strip()
        if "/" in text:
            try:
                net = ipaddress.ip_network(text, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"{label}网段不合法：{item}（示例：192.168.1.0/24 或 100.64.0.0/10）"
                ) from exc
            canonical = str(net)
        else:
            addr = _unwrap_ip(text)
            if addr is None:
                raise ValueError(
                    f"{label} IP 不合法：{item}（示例：192.168.1.50 或 192.168.1.0/24）"
                )
            canonical = str(addr)
        if canonical not in result:
            result.append(canonical)
    return tuple(result)


def validate_web_network_config(raw: Mapping[str, Any]) -> WebNetworkConfig:
    """校验前端或存储传入的网络配置；任意字段非法即抛 ``ValueError``。"""
    if not isinstance(raw, Mapping):
        raise ValueError("网络与访问控制配置必须是对象")

    raw_bind_mode = str(raw.get("bindMode", raw.get("bind_mode", "loopback")) or "loopback").strip()
    if raw_bind_mode not in BIND_MODES:
        raise ValueError(f"非法的监听模式：{raw_bind_mode}（仅支持 loopback / all / custom）")
    bind_mode: BindMode = raw_bind_mode  # type: ignore[assignment]

    raw_bind_hosts = raw.get("bindHosts", raw.get("bind_hosts", (DEFAULT_LOOPBACK,)))
    bind_hosts = parse_bind_hosts(raw_bind_hosts)
    if bind_mode == "custom" and not bind_hosts:
        raise ValueError("选择「指定 IP 地址」时，请至少填写一个本机监听 IP（例如 192.168.1.10）")
    if bind_mode == "loopback":
        bind_hosts = bind_hosts or (DEFAULT_LOOPBACK,)
    elif bind_mode == "all":
        bind_hosts = bind_hosts or ("0.0.0.0",)

    raw_ip_mode = str(raw.get("ipMode", raw.get("ip_mode", "any")) or "any").strip()
    if raw_ip_mode not in IP_MODES:
        raise ValueError(
            f"非法的来源 IP 控制模式：{raw_ip_mode}（仅支持 any / private / allowlist）"
        )
    ip_mode: IpMode = raw_ip_mode  # type: ignore[assignment]

    allowlist = parse_ip_rules(raw.get("allowlist", ()), "白名单")
    blocklist = parse_ip_rules(raw.get("blocklist", ()), "黑名单")
    always_allow_loopback = bool(
        raw.get("alwaysAllowLoopback", raw.get("always_allow_loopback", True))
    )
    trust_proxy_headers = bool(
        raw.get("trustProxyHeaders", raw.get("trust_proxy_headers", False))
    )

    return WebNetworkConfig(
        bind_mode=bind_mode,
        bind_hosts=bind_hosts,
        ip_mode=ip_mode,
        allowlist=allowlist,
        blocklist=blocklist,
        always_allow_loopback=always_allow_loopback,
        trust_proxy_headers=trust_proxy_headers,
    )


def load_web_network_config(home: Path | None = None) -> WebNetworkConfig:
    """读取 ``~/.xsgent/web-network.json``；文件缺失或损坏时回落默认安全配置（仅 127.0.0.1）。"""
    path = network_config_path(home)
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return WebNetworkConfig()
    if not isinstance(raw, dict):
        return WebNetworkConfig()
    try:
        return validate_web_network_config(raw)
    except ValueError:
        return WebNetworkConfig()


def save_web_network_config(config: WebNetworkConfig, home: Path | None = None) -> Path:
    """以 0600 权限原子写入 ``~/.xsgent/web-network.json``。"""
    path = network_config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(config.to_storage(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temp: str | None = None
    try:
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".web-network.")
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        with contextlib.suppress(OSError):
            os.chmod(temp, 0o600)
        os.replace(temp, path)
        temp = None
    finally:
        if temp is not None:
            with contextlib.suppress(OSError):
                Path(temp).unlink(missing_ok=True)
    return path


def _compile_rules(entries: Sequence[str]) -> tuple[IPNetwork, ...]:
    nets: list[IPNetwork] = []
    for item in entries:
        with contextlib.suppress(ValueError):
            nets.append(ipaddress.ip_network(item, strict=False))
    return tuple(nets)


def _ip_matches_any(addr: IPAddress, rules: Sequence[IPNetwork]) -> bool:
    return any(addr.version == net.version and addr in net for net in rules)


def _is_private_or_tailscale(addr: IPAddress) -> bool:
    if addr.is_loopback or addr.is_private or addr.is_link_local:
        return True
    return isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_CGNAT


def evaluate_client_ip(
    client_ip: str | None,
    config: WebNetworkConfig,
    *,
    compiled_allow: Sequence[IPNetwork] | None = None,
    compiled_block: Sequence[IPNetwork] | None = None,
) -> IpDecision:
    """按优先级判定来源 IP 是否允许访问。

    判定顺序：
    1. IP 非法/缺失 -> 拒绝（``invalid_ip``）
    2. 开启 ``always_allow_loopback`` 且为回环地址 -> 放行（``loopback_bypass``）
    3. 命中黑名单（``blocklist``）-> 拒绝（``blocklist``，优先级高于白名单与放行模式）
    4. ``ip_mode == "any"`` -> 放行（``any``）
    5. ``ip_mode == "private"`` -> 本机/局域网/内网/Tailscale 或命中白名单则放行，否则拒绝
    6. ``ip_mode == "allowlist"`` -> 命中白名单则放行，否则拒绝
    """
    if not client_ip:
        if config.ip_mode == "any" and not config.blocklist:
            return IpDecision(True, "any", "")
        return IpDecision(False, "invalid_ip", "")
    addr = _unwrap_ip(client_ip)
    if addr is None:
        if config.ip_mode == "any" and not config.blocklist:
            return IpDecision(True, "any", client_ip.strip())
        return IpDecision(False, "invalid_ip", client_ip.strip())
    normalized = str(addr)

    if config.always_allow_loopback and addr.is_loopback:
        return IpDecision(True, "loopback_bypass", normalized)

    block_nets = compiled_block if compiled_block is not None else _compile_rules(config.blocklist)
    if _ip_matches_any(addr, block_nets):
        return IpDecision(False, "blocklist", normalized)

    if config.ip_mode == "any":
        return IpDecision(True, "any", normalized)

    allow_nets = compiled_allow if compiled_allow is not None else _compile_rules(config.allowlist)
    if config.ip_mode == "private":
        if _is_private_or_tailscale(addr):
            return IpDecision(True, "private", normalized)
        if _ip_matches_any(addr, allow_nets):
            return IpDecision(True, "allowlist", normalized)
        return IpDecision(False, "not_private", normalized)

    # ip_mode == "allowlist"
    if _ip_matches_any(addr, allow_nets):
        return IpDecision(True, "allowlist", normalized)
    return IpDecision(False, "not_in_allowlist", normalized)


def extract_client_ip(scope: Mapping[str, Any], config: WebNetworkConfig) -> str:
    """从 ASGI scope 提取客户端 IP；仅在显式开启 ``trust_proxy_headers`` 时读取代理转发头。"""
    client = scope.get("client")
    peer_ip = str(client[0]) if isinstance(client, (tuple, list)) and client else ""
    if config.trust_proxy_headers:
        headers = scope.get("headers") or ()
        xff = ""
        x_real = ""
        for key, value in headers:
            k = key.lower() if isinstance(key, (bytes, bytearray)) else str(key).lower()
            if k == b"x-forwarded-for" or k == "x-forwarded-for":
                xff = (
                    value.decode("latin-1", "ignore")
                    if isinstance(value, (bytes, bytearray))
                    else str(value)
                )
            elif k == b"x-real-ip" or k == "x-real-ip":
                x_real = (
                    value.decode("latin-1", "ignore")
                    if isinstance(value, (bytes, bytearray))
                    else str(value)
                )
        if xff:
            first = xff.split(",", 1)[0].strip()
            if _unwrap_ip(first) is not None:
                return first
        if x_real and _unwrap_ip(x_real.strip()) is not None:
            return x_real.strip()
    return peer_ip


class WebNetworkPolicy:
    """可热重载的运行期 IP 访问策略缓存（按文件 mtime 自动感知外部变更，支持保存后立即生效）。"""

    def __init__(self, config: WebNetworkConfig | None = None, *, home: Path | None = None) -> None:
        self._home = home
        self._path = network_config_path(home)
        self._mtime_ns: int | None = None
        self._config: WebNetworkConfig = WebNetworkConfig()
        self._allow_nets: tuple[IPNetwork, ...] = ()
        self._block_nets: tuple[IPNetwork, ...] = ()
        if config is not None:
            self.update(config)
        else:
            self.reload()

    @property
    def config(self) -> WebNetworkConfig:
        self._refresh_if_changed()
        return self._config

    def update(self, config: WebNetworkConfig) -> None:
        self._config = config
        self._allow_nets = _compile_rules(config.allowlist)
        self._block_nets = _compile_rules(config.blocklist)
        try:
            self._mtime_ns = self._path.stat().st_mtime_ns
        except OSError:
            self._mtime_ns = None

    def reload(self) -> WebNetworkConfig:
        self.update(load_web_network_config(self._home))
        return self._config

    def _refresh_if_changed(self) -> None:
        try:
            mtime = self._path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime != self._mtime_ns:
            self.reload()

    def check_scope(self, scope: Mapping[str, Any]) -> IpDecision:
        self._refresh_if_changed()
        ip = extract_client_ip(scope, self._config)
        return evaluate_client_ip(
            ip,
            self._config,
            compiled_allow=self._allow_nets,
            compiled_block=self._block_nets,
        )


def detect_local_ips() -> list[str]:
    """枚举本机可用的非回环 IPv4 地址（局域网 / Tailscale / VPN），供设置页快捷选择。"""
    found: list[str] = []

    def _add(raw: str) -> None:
        addr = _unwrap_ip(raw)
        if addr is None or not isinstance(addr, ipaddress.IPv4Address):
            return
        if addr.is_loopback or addr.is_unspecified or addr.is_multicast:
            return
        text = str(addr)
        if text not in found:
            found.append(text)

    # 通过 UDP 路由探测首选出口 IP（不会实际发包）
    for target in (("192.0.2.1", 80), ("100.100.100.100", 80)):
        with (
            contextlib.suppress(OSError),
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
        ):
                sock.connect(target)
                _add(sock.getsockname()[0])

    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))

    return found
