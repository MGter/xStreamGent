#!/usr/bin/env python3
"""Linux smoke with real Web RPC, two real wheels and synthetic release transport/key."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging/bootstrap"))
import supervisor as sup  # noqa: E402
import updater  # noqa: E402

from xsgent.app.update import UpdateService  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "release_manifest", ROOT / "scripts/release_manifest.py"
)
assert spec and spec.loader
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)


def wait_until(predicate, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.25)
    raise AssertionError("timed out awaiting actual service/transaction")


def rpc(port, token, op, args):
    cookie = hashlib.sha256(b"xsgent-web:" + token.encode()).hexdigest()
    with connect(
        f"ws://127.0.0.1:{port}/ws",
        origin=f"http://127.0.0.1:{port}",
        additional_headers={"Cookie": f"xsgent_web_{port}={cookie}"},
    ) as ws:
        ws.send(json.dumps({"id": "smoke", "op": op, "args": args}))
        while True:
            response = json.loads(ws.recv(timeout=10))
            if response.get("re") == "smoke":
                assert not response.get("error"), response
                return response["data"]


def smoke(old_bundle: Path, new_bundle: Path, *, fail_health=False, writer_busy=False):
    with tempfile.TemporaryDirectory(prefix="xsgent-managed-smoke-") as tmp:
        home = Path(tmp) / "home"
        data = home / ".xsgent"
        data.mkdir(parents=True)
        root = home / ".local/share/xsgent"
        env = {
            **os.environ,
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XSGENT_HOME": str(data),
            "XSGENT_MANAGED_ROOT": str(root),
            "XSGENT_BIN_DIR": str(home / ".local/bin"),
        }
        (data / "config.toml").write_text(
            'api_key = "test-only"\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "test"\n'
        )
        token = "synthetic-test-token-" + "a" * 48
        (data / "web-token").write_text(token)
        os.chmod(data / "web-token", 0o600)
        extract = Path(tmp) / "extract"
        extract.mkdir()
        bundle = updater.safe_extract_bundle(old_bundle, extract)
        subprocess.run(
            [str(bundle / "install.sh"), "--managed"], cwd=bundle, env=env, check=True, timeout=240
        )
        active = updater.current_receipt(root)
        assert active
        old = active["version"]
        new = new_bundle.name.removeprefix("xsgent-").removesuffix(".tar.gz")
        assert sup.version_tuple(new) > sup.version_tuple(old)
        if cache := os.environ.get("UV_CACHE_DIR"):
            shutil.copytree(cache, root / "update/cache", dirs_exist_ok=True, symlinks=True)
        private, public = rm.generate_ed25519_keypair(key_id="synthetic-smoke")
        keys = {
            "schema_version": 1,
            "repository": sup.REPOSITORY,
            "repository_id": sup.REPOSITORY_ID,
            "keys": [public],
        }
        updater.atomic_write_json(root / "bootstrap/trusted_keys.json", keys)
        manifest = rm.build_manifest(
            version=new,
            tag=f"v{new}",
            commit="a" * 40,
            repository=sup.REPOSITORY,
            repository_id=sup.REPOSITORY_ID,
            key_id="synthetic-smoke",
            release_sequence=1,
            data_compatibility={"downgrade_safe_to": old},
            assets=[
                {
                    "kind": "linux-bundle",
                    "name": new_bundle.name,
                    "supported": True,
                    "size_bytes": new_bundle.stat().st_size,
                    "sha256": updater.sha256_file(new_bundle),
                }
            ],
        )
        signature = rm.sign_manifest(manifest, private_key_b64=private)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        svc = UpdateService(
            managed_root=root,
            executable=(root / "current").resolve() / ".venv/bin/python",
            verified_lifecycle=True,
        )
        assert svc.check(manifest=manifest, signature=signature, trusted_keys=keys)[
            "updateAvailable"
        ]
        original = dict(os.environ)
        os.environ.update(env)
        supervisor = sup.Supervisor(
            root,
            ["web", "--host", "127.0.0.1", "--port", str(port), "--no-open", "--cwd", str(home)],
            fetch=lambda url, dest, **kw: shutil.copyfile(new_bundle, dest),
        )
        if fail_health:
            check = supervisor.healthy
            supervisor.healthy = lambda version: version != new and check(version)
        thread = threading.Thread(target=supervisor.run, daemon=True)
        thread.start()
        try:
            wait_until(lambda: supervisor.marker("ready").get("version") == old)
            status = rpc(port, token, "update.status", {})
            assert status["canMutate"], status
            writer_fd = None
            if writer_busy:
                import fcntl

                writer_fd = os.open(root / "update/writer.lock", os.O_RDWR)
                fcntl.flock(writer_fd, fcntl.LOCK_SH)
            queued = rpc(
                port,
                token,
                "update.install",
                {
                    "targetTag": manifest["tag"],
                    "expectedRevision": status["stateRevision"],
                    "operationId": "smoke-install",
                },
            )
            assert queued["pendingAction"] == "install"
            if writer_fd is not None:
                wait_until(
                    lambda: (
                        updater.load_transaction(root)["state"] == "staged"
                        and not updater.load_transaction(root)["pending_action"]
                    ),
                    300,
                )
                assert updater.current_receipt(root)["version"] == old
                os.close(writer_fd)
                wait_until(lambda: supervisor.marker("ready").get("version") == old)
                status = rpc(port, token, "update.status", {})
                rpc(
                    port,
                    token,
                    "update.install",
                    {
                        "targetTag": manifest["tag"],
                        "expectedRevision": status["stateRevision"],
                        "operationId": "smoke-install-retry",
                    },
                )
                print("REAL WEB RPC: busy managed writer blocked switch: PASS")
            if fail_health:
                wait_until(lambda: updater.load_transaction(root)["state"] == "rolled_back", 300)
                wait_until(lambda: not (root / "update/maintenance.json").exists())
                assert rpc(port, token, "update.status", {})["install"]["version"] == old
                assert (data / "web-token").read_text() == token
                print("REAL WEB RPC: simulated health failure restored old Web process: PASS")
                return
            wait_until(lambda: updater.load_transaction(root)["state"] == "committed", 300)
            wait_until(lambda: not (root / "update/maintenance.json").exists())
            status = rpc(port, token, "update.status", {})
            assert status["install"]["version"] == new
            assert status["state"] == "committed"
            rollback = rpc(
                port,
                token,
                "update.rollback",
                {"expectedRevision": status["stateRevision"], "operationId": "smoke-rollback"},
            )
            assert rollback["pendingAction"] == "rollback"
            wait_until(
                lambda: (
                    updater.load_transaction(root)["state"] == "rolled_back"
                    and updater.current_receipt(root)["version"] == old
                ),
                120,
            )
            wait_until(lambda: not (root / "update/maintenance.json").exists())
            assert rpc(port, token, "update.status", {})["install"]["version"] == old
            assert (data / "web-token").read_text() == token
            print(f"REAL WEB RPC: {old} -> {new} -> {old}: PASS")
        finally:
            supervisor.stopping = True
            thread.join(timeout=20)
            os.environ.clear()
            os.environ.update(original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("--fail-health", action="store_true")
    parser.add_argument("--writer-busy", action="store_true")
    args = parser.parse_args()
    smoke(
        args.old.resolve(),
        args.new.resolve(),
        fail_health=args.fail_health,
        writer_busy=args.writer_busy,
    )
