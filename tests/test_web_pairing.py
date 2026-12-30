"""Phase 2A Web 短期配对票据测试。"""

from __future__ import annotations

import hmac
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from xsgent.app import pairing
from xsgent.desktop import service
from xsgent.web.hub import Hub
from xsgent.web.read_cache import SingleflightCache
from xsgent.web.server import create_app

TOKEN = "t" * 40


@pytest.fixture
def client() -> Iterator[TestClient]:
    hub = create_autospec(Hub, instance=True)
    hub.closing = False
    hub.read_cache = SingleflightCache()
    with TestClient(create_app(hub, TOKEN), follow_redirects=False) as browser:
        yield browser


def test_ticket_format_and_single_consumption() -> None:
    verifier = pairing.PairingTicketVerifier(TOKEN)
    ticket = pairing.create_pairing_ticket(TOKEN, now=1000, nonce="nonce")
    sig = hmac.new(TOKEN.encode(), b"xsgent-pair:v1:1300:nonce", "sha256").hexdigest()[:32]
    assert ticket == f"v1.1300.nonce.{sig}"
    assert verifier.verify_and_consume(ticket, now=1000)
    assert not verifier.verify_and_consume(ticket, now=1000)


def test_full_verifier_keeps_consumed_tickets_until_skew_expires() -> None:
    verifier = pairing.PairingTicketVerifier(TOKEN, max_consumed=1)
    first = pairing.create_pairing_ticket(TOKEN, now=1000, ttl_seconds=10, nonce="first")
    second = pairing.create_pairing_ticket(TOKEN, now=1000, nonce="second")
    assert verifier.verify_and_consume(first, now=1000)
    assert not verifier.verify_and_consume(second, now=1000)
    assert not verifier.verify_and_consume(first, now=1000)
    assert not verifier.verify_and_consume(second, now=1040)
    assert not verifier.verify_and_consume(first, now=1040)
    assert verifier.verify_and_consume(second, now=1041)
    assert not verifier.verify_and_consume(second, now=1041)
    assert not verifier.verify_and_consume(first, now=1041)


def test_concurrent_consumption_allows_one_login() -> None:
    verifier = pairing.PairingTicketVerifier(TOKEN)
    ticket = pairing.create_pairing_ticket(TOKEN)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(verifier.verify_and_consume, [ticket] * 64)) == 1


def test_ticket_expiry_includes_clock_skew() -> None:
    ticket = pairing.create_pairing_ticket(TOKEN, now=1000)
    verifier = pairing.PairingTicketVerifier(TOKEN)
    assert not verifier.verify_and_consume(ticket, now=1331)
    assert verifier.verify_and_consume(ticket, now=1330)


def test_web_rejects_expired_and_tampered_tickets_without_cookie(client: TestClient) -> None:
    now = time.time()
    ticket = pairing.create_pairing_ticket(TOKEN, now=now, nonce="nonce")
    version, exp, nonce, sig = ticket.split(".")
    for invalid in (
        pairing.create_pairing_ticket(TOKEN, now=now - 331),
        f"{version}.{int(exp) + 1}.{nonce}.{sig}",
        f"{version}.0{exp}.{nonce}.{sig}",
        f"{version}.{exp}.other.{sig}",
        ticket[:-1] + ("0" if ticket[-1] != "0" else "1"),
    ):
        response = client.get("/", params={"ticket": invalid})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
    assert client.get("/", params={"ticket": ticket}).status_code == 303


def test_web_ticket_login_and_replay(client: TestClient) -> None:
    ticket = pairing.create_pairing_ticket(TOKEN)
    response = client.get("/", params={"ticket": ticket})
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "httponly" in response.headers["set-cookie"].lower()
    assert client.get("/").status_code == 200

    replay = client.get("/", params={"ticket": ticket})
    assert replay.status_code == 401
    assert "set-cookie" not in replay.headers
    assert "已过期或已使用" in replay.text


def test_query_token_rejected_but_post_login_remains_compatible(client: TestClient) -> None:
    rejected = client.get("/", params={"token": TOKEN})
    assert rejected.status_code == 401
    assert "set-cookie" not in rejected.headers
    assert "已停用地址栏永久令牌" in rejected.text

    response = client.post("/login", data={"token": TOKEN})
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "httponly" in response.headers["set-cookie"].lower()
    assert client.get("/").status_code == 200


def test_endpoint_login_url_uses_ticket_and_logs_into_app(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "probe_xsgent_server", lambda *_args: {"pid": 1})
    endpoint = service.Endpoint(5123)
    url = endpoint.login_url(TOKEN)
    assert url.startswith(endpoint.url)
    assert set(parse_qs(urlsplit(url).query)) == {"ticket"}
    assert TOKEN not in url
    assert endpoint.login_url(TOKEN) != url
    response = client.get(url)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_pairing_module_has_no_project_dependencies() -> None:
    source = Path(pairing.__file__).read_text("utf-8")
    assert "from xsgent" not in source
    assert "import xsgent" not in source
