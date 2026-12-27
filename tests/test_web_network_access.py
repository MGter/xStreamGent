"""Web 监听 IP 绑定与来源 IP 黑白名单访问控制测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from xsgent.desktop import service as desktop_service
from xsgent.web.network import (
    WebNetworkConfig,
    WebNetworkPolicy,
    evaluate_client_ip,
    extract_client_ip,
    load_web_network_config,
    save_web_network_config,
    validate_web_network_config,
)
from xsgent.web.server import _IPAccessControl


def test_default_config_is_loopback_only(tmp_path: Path) -> None:
    cfg = load_web_network_config(tmp_path)
    assert cfg.bind_mode == "loopback"
    assert cfg.effective_bind_hosts() == ("127.0.0.1",)
    assert cfg.ip_mode == "any"
    assert cfg.always_allow_loopback is True
    assert cfg.trust_proxy_headers is False


def test_save_and_load_roundtrip_and_desktop_ensure_loopback(tmp_path: Path) -> None:
    cfg = validate_web_network_config(
        {
            "bindMode": "custom",
            "bindHosts": "192.168.1.20\n100.64.0.8 # tailscale",
            "ipMode": "private",
            "allowlist": "203.0.113.10, 198.51.100.0/24",
            "blocklist": "192.168.1.99",
            "alwaysAllowLoopback": True,
            "trustProxyHeaders": False,
        }
    )
    save_web_network_config(cfg, tmp_path)
    loaded = load_web_network_config(tmp_path)
    assert loaded == cfg
    assert loaded.effective_bind_hosts() == ("192.168.1.20", "100.64.0.8")
    assert loaded.effective_bind_hosts(ensure_loopback=True) == (
        "127.0.0.1",
        "192.168.1.20",
        "100.64.0.8",
    )

    cmd = desktop_service.server_command(5080, tmp_path, home=tmp_path)
    assert cmd.count("--host") == 3
    assert "127.0.0.1" in cmd
    assert "192.168.1.20" in cmd
    assert "100.64.0.8" in cmd


def test_bind_mode_all_and_validation_errors() -> None:
    all_cfg = validate_web_network_config({"bindMode": "all"})
    assert all_cfg.effective_bind_hosts() == ("0.0.0.0",)
    assert all_cfg.effective_bind_hosts(ensure_loopback=True) == ("0.0.0.0",)

    with pytest.raises(ValueError, match="指定 IP 地址"):
        validate_web_network_config({"bindMode": "custom", "bindHosts": ""})
    with pytest.raises(ValueError, match="绑定 IP 不合法"):
        validate_web_network_config({"bindMode": "custom", "bindHosts": "not-an-ip"})
    with pytest.raises(ValueError, match="白名单"):
        validate_web_network_config({"allowlist": "999.999.1.1"})
    with pytest.raises(ValueError, match="黑名单"):
        validate_web_network_config({"blocklist": "192.168.1.0/99"})


def test_evaluate_ip_precedence_and_ipv4_mapped() -> None:
    cfg = WebNetworkConfig(
        ip_mode="allowlist",
        allowlist=("192.168.1.0/24", "100.64.0.10"),
        blocklist=("192.168.1.99",),
        always_allow_loopback=True,
    )
    # 1) 防锁死：本机回环始终放行
    assert evaluate_client_ip("127.0.0.1", cfg).allowed is True
    assert evaluate_client_ip("::1", cfg).allowed is True
    # 2) 黑名单优先于白名单
    blocked = evaluate_client_ip("192.168.1.99", cfg)
    assert blocked.allowed is False
    assert blocked.reason == "blocklist"
    # 3) IPv4-mapped IPv6 正确解包并匹配白名单/黑名单
    assert evaluate_client_ip("::ffff:192.168.1.50", cfg).allowed is True
    assert evaluate_client_ip("::ffff:192.168.1.99", cfg).allowed is False
    # 4) 不在白名单则拒绝
    denied = evaluate_client_ip("10.0.0.5", cfg)
    assert denied.allowed is False
    assert denied.reason == "not_in_allowlist"


def test_evaluate_private_mode_allows_lan_and_tailscale() -> None:
    cfg = WebNetworkConfig(
        ip_mode="private",
        allowlist=("203.0.113.7",),
        blocklist=("192.168.1.250",),
    )
    assert evaluate_client_ip("192.168.1.20", cfg).allowed is True
    assert evaluate_client_ip("10.0.0.8", cfg).allowed is True
    assert evaluate_client_ip("172.16.5.4", cfg).allowed is True
    assert evaluate_client_ip("100.64.12.34", cfg).allowed is True  # Tailscale CGNAT
    assert evaluate_client_ip("203.0.113.7", cfg).allowed is True  # 额外白名单
    assert evaluate_client_ip("192.168.1.250", cfg).allowed is False  # 黑名单拦截
    assert evaluate_client_ip("8.8.8.8", cfg).allowed is False  # 公网拒绝


def test_proxy_headers_ignored_by_default() -> None:
    scope: dict[str, Any] = {
        "client": ("127.0.0.1", 50000),
        "headers": [(b"x-forwarded-for", b"203.0.113.55, 10.0.0.1")],
    }
    assert extract_client_ip(scope, WebNetworkConfig(trust_proxy_headers=False)) == "127.0.0.1"
    assert extract_client_ip(scope, WebNetworkConfig(trust_proxy_headers=True)) == "203.0.113.55"


def test_ip_access_control_middleware_hot_reload(tmp_path: Path) -> None:
    async def ok_app(scope: Any, receive: Any, send: Any) -> None:
        del scope, receive
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    policy = WebNetworkPolicy(
        WebNetworkConfig(
            ip_mode="allowlist",
            allowlist=("192.168.1.10",),
            always_allow_loopback=False,
        ),
        home=tmp_path,
    )
    app = _IPAccessControl(ok_app, policy)

    # TestClient 默认 client=("testclient", 50000)，可通过 trust_proxy_headers 或自定义 client 测试
    policy.update(
        WebNetworkConfig(
            ip_mode="allowlist",
            allowlist=("192.168.1.10",),
            always_allow_loopback=False,
            trust_proxy_headers=True,
        )
    )
    client = TestClient(app)
    r_denied = client.get("/", headers={"X-Forwarded-For": "192.168.1.99"})
    assert r_denied.status_code == 403
    assert "192.168.1.99" in r_denied.text

    r_ok = client.get("/", headers={"X-Forwarded-For": "192.168.1.10"})
    assert r_ok.status_code == 200
    assert r_ok.text == "ok"

    # 热更新：把 192.168.1.10 拉入黑名单，立即拦截，无需重启
    policy.update(
        WebNetworkConfig(
            ip_mode="allowlist",
            allowlist=("192.168.1.10",),
            blocklist=("192.168.1.10",),
            always_allow_loopback=False,
            trust_proxy_headers=True,
        )
    )
    r_blocked_now = client.get("/", headers={"X-Forwarded-For": "192.168.1.10"})
    assert r_blocked_now.status_code == 403
