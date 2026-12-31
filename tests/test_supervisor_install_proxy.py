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


def test_explicit_update_proxy_in_clean_install_env(
    supervisor, monkeypatch, tmp_path: Path
) -> None:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(key, raising=False)
    env = supervisor.clean_install_env(
        tmp_path / "root", tmp_path / "scratch", proxy_url="http://127.0.0.1:7890/"
    )
    assert env["HTTP_PROXY"] == env["http_proxy"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://127.0.0.1:7890"
    assert env["UV_SYSTEM_CERTS"] == env["UV_NATIVE_TLS"] == "true"

    bad_env = supervisor.clean_install_env(
        tmp_path / "root", tmp_path / "scratch", proxy_url="http://user:secret@127.0.0.1:7890"
    )
    assert "HTTP_PROXY" not in bad_env and "HTTPS_PROXY" not in bad_env


def test_supervisor_preview_exact_predecessor_and_independent_sequence(
    supervisor, tmp_path: Path
) -> None:
    import json

    spec = importlib.util.spec_from_file_location(
        "preview_test_manifest", BOOTSTRAP.parents[1] / "scripts/release_manifest.py"
    )
    assert spec and spec.loader
    rm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rm)
    root = tmp_path / "managed"
    old = root / "versions/0.30.0-fixture"
    (old / ".venv/bin").mkdir(parents=True)
    (old / ".venv/bin/python").touch()
    (root / "current").symlink_to("versions/0.30.0-fixture")
    receipt = {
        "install_mode": "managed",
        "version": "0.30.0",
        "channel": "stable",
        "release_sequence": 3,
        "commit": "a" * 40,
    }
    (old / "install-receipt.json").write_text(json.dumps(receipt))
    (root / "bootstrap").mkdir()
    (root / "update").mkdir()
    (root / "update/high-water.json").write_text('{"sequence":3}')
    secret, key = rm.generate_ed25519_keypair(key_id="preview-fixture")
    (root / "bootstrap/trusted_keys.json").write_text(
        json.dumps(
            {
                "repository": "MGter/xStreamGent",
                "repository_id": 1511464444,
                "keys": [key],
            }
        )
    )
    manifest = rm.build_manifest(
        version="0.31.0",
        tag="v0.31.0-preview.1",
        channel="preview",
        commit="b" * 40,
        key_id="preview-fixture",
        release_sequence=1,
        repository_id=1511464444,
        data_compatibility={
            "sessions_schema": 1,
            "settings_schema": 1,
            "downgrade_safe_to": "0.30.0",
            "downgrade_safe_to_commit": "a" * 40,
        },
        assets=[
            {
                "kind": "linux-bundle",
                "name": "xsgent-0.31.0.tar.gz",
                "size_bytes": 123,
                "sha256": "c" * 64,
                "supported": True,
            }
        ],
    )

    def tx_for(m):
        return {
            "from_version": receipt["version"],
            "from_version_dir": old.name,
            "target_tag": m["tag"],
            "target_commit": m["commit"],
            "preview_manifest": m,
            "preview_signature": rm.sign_manifest(m, private_key_b64=secret),
        }

    assert supervisor.verified_candidate(root, tx_for(manifest), channel="preview")[0] == manifest
    wrong = {
        **manifest,
        "data_compatibility": {
            **manifest["data_compatibility"],
            "downgrade_safe_to_commit": "d" * 40,
        },
    }
    with pytest.raises(supervisor.upd.UpdaterError) as exc:
        supervisor.verified_candidate(root, tx_for(wrong), channel="preview")
    assert exc.value.code == "incompatible_data"
    (root / "update/preview-high-water.json").write_text('{"sequence":1}')
    with pytest.raises(supervisor.upd.UpdaterError):
        supervisor.verified_candidate(root, tx_for(manifest), channel="preview")
    assert (root / "current").resolve() == old


def test_source_stage_rejects_unconfirmed_sha_before_io(supervisor, tmp_path) -> None:
    with pytest.raises(supervisor.upd.UpdaterError) as exc:
        supervisor.stage_dev_commit(
            tmp_path,
            {
                "target_sha": "a" * 40,
                "allow_unverified_dev": True,
                "target_commit": "a" * 40,
                "dev_candidate": {"branch": "master", "sha": "b" * 40},
            },
        )
    assert exc.value.code == "candidate_mismatch"
    assert not (tmp_path / "versions").exists()


def test_source_stage_master_advance_never_changes_current(
    supervisor, monkeypatch, tmp_path: Path
) -> None:
    import json

    root = tmp_path / "managed"
    old = root / "versions/0.30.0-fixture"
    (old / ".venv/bin").mkdir(parents=True)
    (old / ".venv/bin/python").touch()
    (root / "current").symlink_to("versions/0.30.0-fixture")
    (root / "update").mkdir()
    (old / "install-receipt.json").write_text(
        json.dumps(
            {
                "install_mode": "managed",
                "version": "0.30.0",
                "channel": "stable",
                "uv_path": sys.executable,
                "extras": [],
            }
        )
    )
    monkeypatch.setattr(
        supervisor.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 10**10})()
    )
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="b" * 40 + "\n")

    monkeypatch.setattr(supervisor, "run_stage_command", run)
    with pytest.raises(supervisor.upd.UpdaterError) as exc:
        supervisor.stage_dev_commit(
            root,
            {
                "target_sha": "a" * 40,
                "allow_unverified_dev": True,
                "target_commit": "a" * 40,
                "dev_candidate": {"branch": "master", "sha": "a" * 40},
                "from_version_dir": old.name,
                "from_version": "0.30.0",
                "state_revision": 1,
                "operation_id": "advance",
            },
        )
    assert exc.value.code == "candidate_mismatch"
    assert len(commands) == 2
    assert (root / "current").resolve() == old
    assert list((root / "versions").iterdir()) == [old]


def test_supervisor_interrupted_switch_restores_both_pointers(supervisor, tmp_path: Path) -> None:
    import json

    root = tmp_path / "managed"
    for name in ("0.30.0-before", "0.31.0-next", "0.29.0-prior"):
        directory = root / "versions" / name
        (directory / ".venv/bin").mkdir(parents=True)
        (directory / ".venv/bin/python").touch()
        (directory / "install-receipt.json").write_text(
            json.dumps(
                {
                    "install_mode": "managed",
                    "version": name.split("-")[0],
                }
            )
        )
    (root / "current").symlink_to("versions/0.31.0-next")
    (root / "previous").symlink_to("versions/0.30.0-before")
    (root / "update").mkdir()
    (root / "update/transaction.json").write_text(
        json.dumps(
            {
                "state": "starting",
                "pending_action": "install_preview",
                "old_target": "versions/0.30.0-before",
                "prior_previous": "versions/0.29.0-prior",
                "state_revision": 3,
                "operation_id": "interrupted",
            }
        )
    )
    supervisor.Supervisor(root, []).recover()
    assert (root / "current").resolve() == root / "versions/0.30.0-before"
    assert (root / "previous").resolve() == root / "versions/0.29.0-prior"
    assert supervisor.upd.load_transaction(root)["state"] == "rolled_back"


def _cancel_fixture(supervisor, monkeypatch, tmp_path: Path):
    """Actual production UpdateService feature gate (not verified_lifecycle bypass)."""
    import json

    from xsgent.app.update import UpdateService

    root = tmp_path / "managed"
    old = root / "versions/0.30.0-fixture"
    exe = old / ".venv/bin/python"
    exe.parent.mkdir(parents=True)
    exe.touch()
    receipt = {
        "install_mode": "managed",
        "version": "0.30.0",
        "channel": "stable",
        "uv_path": sys.executable,
        "extras": [],
        "commit": "a" * 40,
    }
    (old / "install-receipt.json").write_text(json.dumps(receipt))
    (root / "current").symlink_to(f"versions/{old.name}")
    (root / "update").mkdir()
    (root / "bootstrap").mkdir()
    (root / "bootstrap/updater.py").touch()
    (root / "bootstrap/supervisor.py").touch()
    (root / "bootstrap/trusted_keys.json").write_text(json.dumps({"keys": [{"status": "active"}]}))
    monkeypatch.setenv("XSGENT_UPDATE_SUPERVISOR", "1" * 32)
    monkeypatch.setenv("XSGENT_UPDATE_FEATURES", "channels-v2")
    monkeypatch.setenv("XSGENT_UPDATE_CANCEL_PROTOCOL", "intent-v1")
    monkeypatch.setattr(
        supervisor.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 10**10})()
    )
    tx = supervisor.upd.save_transaction(
        root,
        {
            **supervisor.upd.default_transaction_state(),
            "operation_id": "fixture-upgrade",
            "cancel_generation": "a" * 32,
            "pending_action": "install",
        },
        new_state="checking",
    )
    service = UpdateService(managed_root=root, executable=exe)
    assert service.install_info().update_supported
    return root, old, receipt, tx, service


def test_cancel_during_download_does_not_need_stage_lock(supervisor, monkeypatch, tmp_path):
    root, old, receipt, tx, service = _cancel_fixture(supervisor, monkeypatch, tmp_path)

    def verified(*args, **kwargs):
        return (
            {"version": "0.31.0", "tag": "v0.31.0"},
            {"size_bytes": 100, "sha256": "a" * 64, "name": "fixture.tar.gz"},
            old,
            receipt,
        )

    monkeypatch.setattr(supervisor, "verified_candidate", verified)

    def fetch(url, dest, **kwargs):
        dest.write_bytes(b"synthetic partial download")
        rev = supervisor.upd.load_transaction(root)["state_revision"]
        # The caller really cannot grab the main lock: cancellation must go
        # through its own bounded intent, not overwrite the transaction.
        status = service.request_cancel(expected_revision=rev, operation_id="fixture-upgrade")
        assert status["cancelRequested"] is True
        assert status["pendingAction"] == "install"
        assert status["state"] == "downloading"

    with supervisor.upd.exclusive_updater_lock(root):
        with pytest.raises(supervisor.upd.UpdaterError) as exc:
            supervisor.stage(
                root,
                tx,
                fetch=fetch,
                checkpoint=lambda: supervisor.check_cancel(root, tx),
            )
        assert exc.value.code == "cancelled"

    assert (root / "current").resolve() == old
    assert list((root / "versions").iterdir()) == [old]
    assert list((root / "update/staging-v1").iterdir()) == []
    # New operation generation cannot be cancelled by a stale accepted intent.
    next_tx = supervisor.upd.save_transaction(
        root, {**tx, "cancel_generation": "b" * 32}, new_state="checking"
    )
    supervisor.check_cancel(root, next_tx)


def test_cancel_after_drain_prevents_pointer_switch(supervisor, monkeypatch, tmp_path):
    root, old, _receipt, tx, service = _cancel_fixture(supervisor, monkeypatch, tmp_path)
    target = root / "versions/0.31.0-next"
    target.mkdir()
    instance = supervisor.Supervisor(root, [])
    restarted = []

    def drain(_tx):
        current = supervisor.upd.load_transaction(root)
        assert current["state"] == "waiting_idle"
        status = service.request_cancel(
            expected_revision=current["state_revision"],
            operation_id=current["operation_id"],
        )
        assert status["cancelRequested"]
        return True

    monkeypatch.setattr(instance, "drain", drain)
    monkeypatch.setattr(instance, "start", lambda **kwargs: restarted.append(True))
    assert instance.acquire_writer()
    try:
        with supervisor.upd.exclusive_updater_lock(root):
            with pytest.raises(supervisor.upd.UpdaterError) as exc:
                instance.switch(tx, target)
            assert exc.value.code == "cancelled"
        assert restarted == [True]
        assert (root / "current").resolve() == old
        assert not (root / "previous").exists()
        assert not (root / "update/maintenance.json").exists()
    finally:
        instance.release_writer()


def test_cancel_after_switch_journal_is_refused(supervisor, monkeypatch, tmp_path):
    from xsgent.app.update import UpdateError

    root, _old, _receipt, tx, service = _cancel_fixture(supervisor, monkeypatch, tmp_path)
    tx = supervisor.upd.save_transaction(root, tx, new_state="switching")
    with supervisor.upd.exclusive_updater_lock(root), pytest.raises(UpdateError) as exc:
        service.request_cancel(
            expected_revision=tx["state_revision"], operation_id=tx["operation_id"]
        )
    assert getattr(exc.value, "code", None) == "cannot_cancel"
    assert not (root / "update/cancel-intent.json").exists()


def test_recover_verified_stage_workspace_after_process_exit(supervisor, tmp_path):
    root = tmp_path / "managed"
    (root / "update").mkdir(parents=True)
    # Actual abruptly exited process, so no finally handler runs.
    script = """
import os, sys
from pathlib import Path
from supervisor import stage_workspace
context = stage_workspace(Path(sys.argv[1]))
scratch, fd = context.__enter__()
(scratch / 'bundle.tar.gz').write_bytes(b'synthetic partial')
print(scratch, flush=True)
os._exit(0)
"""
    dead = Path(
        subprocess.check_output(
            [sys.executable, "-c", script, str(root)], cwd=BOOTSTRAP, text=True
        ).strip()
    )
    retained = root / "update/stage-unknown-old"
    retained.mkdir()
    unknown = dead.parent / "unknown"
    unknown.mkdir()
    assert dead.exists()
    with supervisor.upd.exclusive_updater_lock(root):
        supervisor.Supervisor(root, []).recover()
    assert not dead.exists()
    assert retained.is_dir() and unknown.is_dir()


def test_recovery_refuses_live_stage_lease(supervisor, tmp_path):
    root = tmp_path / "managed"
    (root / "update").mkdir(parents=True)
    with supervisor.stage_workspace(root) as (scratch, _):
        (scratch / "active").touch()
        with pytest.raises(supervisor.upd.UpdaterError) as exc:
            supervisor.Supervisor(root, []).recover()
        assert exc.value.code == "stage_busy"
        assert (scratch / "active").is_file()
    assert not scratch.exists()


def test_stage_command_cancels_and_reaps_child(supervisor, tmp_path):
    import time

    root = tmp_path / "managed"
    (root / "update").mkdir(parents=True)
    with supervisor.stage_workspace(root) as (scratch, fd):
        marker = scratch / "ready"
        code = """
import os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}')
time.sleep(30)
"""

        def check():
            if marker.exists() and marker.read_text().strip():
                raise supervisor.upd.UpdaterError("fixture cancellation", code="cancelled")

        started = time.monotonic()
        with pytest.raises(supervisor.upd.UpdaterError) as exc:
            supervisor.run_stage_command(
                [sys.executable, "-c", code, str(marker)],
                checkpoint=check,
                lease_fd=fd,
                cwd=scratch,
                env={},
                timeout=30,
                capture_output=True,
            )
        assert exc.value.code == "cancelled"
        assert time.monotonic() - started < 6
        leader, child = marker.read_text().split()
        assert not Path(f"/proc/{leader}").exists()
        # The grandchild may be briefly a reparented zombie, but must not be running.
        until = time.monotonic() + 3
        while time.monotonic() < until:
            try:
                state = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            time.sleep(0.05)
        else:
            pytest.fail("installer grandchild still running")
    assert not scratch.exists()


def test_cancel_while_waiting_for_busy_web_drain_is_prompt(supervisor, monkeypatch, tmp_path):
    import time

    root, old, _receipt, tx, service = _cancel_fixture(supervisor, monkeypatch, tmp_path)
    instance = supervisor.Supervisor(root, [])
    real_write = supervisor.upd.write_maintenance

    def write(root, **kwargs):
        real_write(root, **kwargs)
        current = supervisor.upd.load_transaction(root)
        service.request_cancel(
            expected_revision=current["state_revision"], operation_id=current["operation_id"]
        )

    monkeypatch.setattr(supervisor.upd, "write_maintenance", write)
    start = time.monotonic()
    with (
        supervisor.upd.exclusive_updater_lock(root),
        pytest.raises(supervisor.upd.UpdaterError) as exc,
    ):
        instance.switch(tx, root / "versions/unreached")
    assert exc.value.code == "cancelled"
    assert time.monotonic() - start < 3
    assert not (root / "update/maintenance.json").exists()
    assert (root / "current").resolve() == old


def test_crash_stage_recovery_waits_for_inherited_live_child_lease(supervisor, tmp_path):
    import time

    root = tmp_path / "managed"
    (root / "update").mkdir(parents=True)
    # Parent exits abruptly with a live installer child holding the same
    # lease; startup must not delete the stage until that child exits.
    script = """
import os, subprocess, sys
from pathlib import Path
from supervisor import stage_workspace
context = stage_workspace(Path(sys.argv[1]))
scratch, fd = context.__enter__()
(scratch / 'partial').touch()
subprocess.Popen(
    [sys.executable, '-c', 'import time; time.sleep(1.5)'],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(fd,),
)
print(scratch, flush=True)
os._exit(0)
"""
    scratch = Path(
        subprocess.check_output(
            [sys.executable, "-c", script, str(root)], cwd=BOOTSTRAP, text=True
        ).strip()
    )
    with (
        supervisor.upd.exclusive_updater_lock(root),
        pytest.raises(supervisor.upd.UpdaterError) as exc,
    ):
        supervisor.Supervisor(root, []).recover()
    assert exc.value.code == "stage_busy"
    assert (scratch / "partial").exists()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with supervisor.upd.exclusive_updater_lock(root):
                supervisor.Supervisor(root, []).recover()
        except supervisor.upd.UpdaterError as err:
            assert err.code == "stage_busy"
            time.sleep(0.05)
        else:
            break
    else:
        pytest.fail("installer lease never released")
    assert not scratch.exists()


def test_source_stage_supports_custom_branch_and_rejects_bad_branch(
    supervisor, monkeypatch, tmp_path: Path
) -> None:
    import json

    branch = "feat/windows-desktop-packaging"
    sha = "a" * 40

    # 拒绝非法分支名与分支不匹配
    for bad_branch in ("-upload-pack=evil", "foo..bar", "refs/heads/master"):
        with pytest.raises(supervisor.upd.UpdaterError) as bad_exc:
            supervisor.stage_dev_commit(
                tmp_path,
                {
                    "target_sha": sha,
                    "target_branch": bad_branch,
                    "allow_unverified_dev": True,
                    "target_commit": sha,
                    "dev_candidate": {"branch": bad_branch, "sha": sha},
                },
            )
        assert bad_exc.value.code == "candidate_mismatch"

    with pytest.raises(supervisor.upd.UpdaterError) as mis_exc:
        supervisor.stage_dev_commit(
            tmp_path,
            {
                "target_sha": sha,
                "target_branch": branch,
                "allow_unverified_dev": True,
                "target_commit": sha,
                "dev_candidate": {"branch": "master", "sha": sha},
            },
        )
    assert mis_exc.value.code == "candidate_mismatch"

    # 合法自定义分支应传入 --branch <branch> --，且遇到 SHA 变化仍拒绝切换
    root = tmp_path / "managed"
    old = root / "versions/0.30.0-fixture"
    (old / ".venv/bin").mkdir(parents=True)
    (old / ".venv/bin/python").touch()
    (root / "current").symlink_to("versions/0.30.0-fixture")
    (root / "update").mkdir()
    (old / "install-receipt.json").write_text(
        json.dumps(
            {
                "install_mode": "managed",
                "version": "0.30.0",
                "channel": "stable",
                "uv_path": sys.executable,
                "extras": [],
            }
        )
    )
    monkeypatch.setattr(
        supervisor.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 10**10})()
    )
    commands: list[list[str]] = []

    def run(args, **kwargs):
        commands.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="b" * 40 + "\n")

    monkeypatch.setattr(supervisor, "run_stage_command", run)
    with pytest.raises(supervisor.upd.UpdaterError) as adv:
        supervisor.stage_dev_commit(
            root,
            {
                "target_sha": sha,
                "target_branch": branch,
                "allow_unverified_dev": True,
                "target_commit": sha,
                "dev_candidate": {"branch": branch, "sha": sha},
                "from_version_dir": old.name,
                "from_version": "0.30.0",
                "state_revision": 1,
                "operation_id": "branch-advance",
            },
        )
    assert adv.value.code == "candidate_mismatch"
    assert branch in str(adv.value)
    assert len(commands) == 2
    clone_cmd = commands[0]
    b_idx = clone_cmd.index("--branch")
    assert clone_cmd[b_idx + 1] == branch
    assert clone_cmd[b_idx + 2] == "--"
