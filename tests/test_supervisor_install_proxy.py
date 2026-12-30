"""0046: updater dependency subprocesses accept only credential-free local proxies."""

from __future__ import annotations

import http.server
import importlib.util
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux managed bootstrap")
BOOTSTRAP = Path(__file__).resolve().parents[1] / "packaging" / "bootstrap"


@pytest.fixture
def supervisor(monkeypatch):
    # Isolate the bootstrap's absolute sibling import and its sys.path insertion.
    monkeypatch.setattr(sys, "path", list(sys.path))
    upd_spec = importlib.util.spec_from_file_location("updater", BOOTSTRAP / "updater.py")
    assert upd_spec and upd_spec.loader
    upd = importlib.util.module_from_spec(upd_spec)
    monkeypatch.setitem(sys.modules, "updater", upd)
    upd_spec.loader.exec_module(upd)
    spec = importlib.util.spec_from_file_location("fixture_supervisor", BOOTSTRAP / "supervisor.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:30809", "http://127.0.0.1:30809"),
        ("https://127.0.0.2:8443/", "https://127.0.0.2:8443"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ],
)
def test_local_proxy_canonicalization(supervisor, value, expected):
    assert supervisor._local_install_proxy(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "http://user:secret@127.0.0.1:30809",
        "http://@127.0.0.1:30809",
        "http://127.0.0.1:30809@evil.invalid:8080",
        "http://example.invalid:8080",
        "http://192.0.2.1:8080",
        "http://0.0.0.0:8080",
        "http://localhost:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://[::]:8080",
        "http://[::1%25eth0]:8080",
        "socks5://127.0.0.1:8080",
        "http://127.0.0.1:8080/proxy",
        "http://127.0.0.1:8080?token=fixture",
        "http://127.0.0.1:8080#",
        "http://127.0.0.1:8080?",
        "http://127.0.0.1:8080\n",
        "http://127.0.0.1:8080\\malformed",
        "http://127.0.0.1:8080%40evil.invalid",
        "http://127.1:8080",
        "http://[::1",
    ],
)
def test_proxy_rejects_unsafe_or_ambiguous_values(supervisor, value):
    assert supervisor._local_install_proxy(value) is None


def test_install_env_does_not_inherit_credentials_indexes_or_other_proxies(
    supervisor, monkeypatch, tmp_path: Path
) -> None:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9876")
    monkeypatch.setenv("https_proxy", "http://[::1]:8888")
    monkeypatch.setenv("HTTP_PROXY", "http://login:fixture@127.0.0.1:7777")
    for key in (
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "UV_NATIVE_TLS",
        "UV_SYSTEM_CERTS",
        "UV_INSECURE_HOST",
        "SSL_CERT_FILE",
        "PIP_CERT",
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "PYTHONPATH",
        "XSGENT_API_KEY",
    ):
        monkeypatch.setenv(key, "fixture-private-value")
    env = supervisor.clean_install_env(tmp_path / "root", tmp_path / "scratch")
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://[::1]:8888"
    assert set(env) == {
        "PATH",
        "HOME",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "UV_NO_CONFIG",
        "UV_PYTHON_DOWNLOADS",
        "PYTHONNOUSERSITE",
        "XSGENT_HOME",
        "LANG",
        "HTTPS_PROXY",
        "https_proxy",
        "UV_SYSTEM_CERTS",
        "UV_NATIVE_TLS",
    }
    assert env["UV_NO_CONFIG"] == "1" and env["UV_PYTHON_DOWNLOADS"] == "never"
    assert env["UV_SYSTEM_CERTS"] == env["UV_NATIVE_TLS"] == "true"
    assert "fixture-private-value" not in str(env)


def test_explicit_invalid_lowercase_not_overridden(supervisor, monkeypatch, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9876")
    monkeypatch.setenv("https_proxy", "http://remote.invalid:8080")
    env = supervisor.clean_install_env(tmp_path, tmp_path)
    assert "HTTPS_PROXY" not in env and "https_proxy" not in env


def test_without_local_proxy_keeps_original_install_tls_defaults(supervisor, monkeypatch, tmp_path):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("UV_SYSTEM_CERTS", "true")
    monkeypatch.setenv("UV_NATIVE_TLS", "true")
    env = supervisor.clean_install_env(tmp_path, tmp_path)
    assert "UV_SYSTEM_CERTS" not in env and "UV_NATIVE_TLS" not in env


def test_actual_uv_child_uses_local_connect_proxy_without_credentials(
    supervisor, monkeypatch, tmp_path: Path
) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv executable unavailable")
    seen: list[tuple[str, str | None]] = []

    class LocalProxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            seen.append((self.path, self.headers.get("Proxy-Authorization")))
            # A closed fake proxy: prove uv connects to it without forwarding traffic.
            self.send_error(403, "fixture proxy does not forward")

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalProxy)
    except OSError:
        pytest.skip("environment does not allow loopback sockets")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("GITHUB_TOKEN", "fixture-token-never-forward")
        env = supervisor.clean_install_env(tmp_path / "root", tmp_path)
        proc = subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--dry-run",
                "--python",
                sys.executable,
                "--index-url",
                "https://example.invalid/simple",
                "xsgent-proxy-probe-fixture",
            ],
            env=env,
            cwd=tmp_path,
            timeout=30,
            capture_output=True,
            check=False,
        )
        assert proc.returncode != 0
        assert seen and all(host == "example.invalid:443" and auth is None for host, auth in seen)
        assert b"fixture-token-never-forward" not in proc.stderr
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
