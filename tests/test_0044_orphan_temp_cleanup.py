"""Recovery only for private, verified, unlocked process leases."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from xsgent.app.audit import temp_lease as leases

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="verified recovery Linux-only")


@linux_only
def test_recovery_preserves_live_unknown_legacy_and_link(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    live = leases.AuditTempLease(root)
    live_path = Path(live.name)
    legacy = root / "xsgent-audit-old"
    legacy.mkdir()
    (legacy / "keep").write_text("keep")
    malformed = leases.AuditTempLease(root)
    malformed_path = Path(malformed.name)
    (malformed_path / ".owner.json").write_text("invalid")
    assert malformed._fd is not None
    os.close(malformed._fd)
    malformed._fd = None
    # Real process exit releases the lease without normal cleanup.
    script = (
        "import os,sys; from pathlib import Path; "
        "from xsgent.app.audit.temp_lease import AuditTempLease; "
        "lease=AuditTempLease(Path(sys.argv[1])); print(lease.name,flush=True); os._exit(0)"
    )
    dead = Path(
        subprocess.check_output([sys.executable, "-c", script, str(root)], text=True).strip()
    )
    target = tmp_path / "keep"
    target.mkdir()
    (root / ("export-" + "a" * 32)).symlink_to(target, target_is_directory=True)
    with monkeypatch.context() as patch:
        patch.setattr(leases, "_dead", lambda pid: False)
        assert leases.cleanup_orphan_audit_temp_dirs(root) == 0
    assert dead.exists()
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 1
    assert not dead.exists()
    assert live_path.exists() and malformed_path.exists() and legacy.exists() and target.exists()
    live.cleanup()


@linux_only
def test_wrong_namespace_and_pid_reuse_preserved(tmp_path: Path) -> None:
    root = tmp_path / "root"
    lease = leases.AuditTempLease(root)
    path = Path(lease.name)
    assert lease._fd is not None
    os.close(lease._fd)
    lease._fd = None
    marker_path = path / ".owner.json"
    marker = json.loads(marker_path.read_text())
    marker["identity"]["pidns"] = "unknown"
    marker_path.write_text(json.dumps(marker))
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 0
    assert path.exists()
    marker["identity"] = leases._linux_identity()
    marker["pid"] = os.getpid()
    marker_path.write_text(json.dumps(marker))
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 0
    assert path.exists()


def test_normal_lease_and_unknown_platform(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    lease = leases.AuditTempLease(root)
    path = Path(lease.name)
    (path / "audit.zip").write_bytes(b"test")
    monkeypatch.setattr(leases, "_linux_identity", lambda: None)
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 0
    assert path.exists()
    lease.cleanup()
    assert not path.exists()


@linux_only
def test_real_web_startup_reclaims_dead_but_preserves_other_roots(
    tmp_path: Path, monkeypatch
) -> None:
    from pydantic import SecretStr
    from starlette.testclient import TestClient

    from xsgent.agent.session import SessionStore
    from xsgent.config import Settings
    from xsgent.web.hub import Hub
    from xsgent.web.server import create_app

    root = tmp_path / "private"
    monkeypatch.setattr(leases, "audit_temp_root", lambda: root)
    living = leases.AuditTempLease(root)
    script = (
        "import os,sys; from pathlib import Path; "
        "from xsgent.app.audit.temp_lease import AuditTempLease; "
        "lease=AuditTempLease(Path(sys.argv[1])); print(lease.name,flush=True); os._exit(0)"
    )
    dead = Path(
        subprocess.check_output([sys.executable, "-c", script, str(root)], text=True).strip()
    )
    outside = tmp_path / "xsgent-audit-legacy"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    hub = Hub(
        settings=Settings(api_key=SecretStr("fake"), model="fake"),
        root=tmp_path,
        store=SessionStore(tmp_path / "sessions"),
    )
    try:
        with TestClient(create_app(hub, "fake")):
            assert not dead.exists()
            assert Path(living.name).exists()
            assert (outside / "keep").read_text() == "keep"
    finally:
        living.cleanup()


@linux_only
def test_cross_process_lease_blocks_concurrent_recovery(tmp_path: Path) -> None:
    root = tmp_path / "private"
    code = (
        "import os,sys; from pathlib import Path; "
        "from xsgent.app.audit.temp_lease import AuditTempLease; "
        "lease=AuditTempLease(Path(sys.argv[1])); print(lease.name,flush=True); "
        "sys.stdin.read(); os._exit(0)"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", code, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert worker.stdout is not None
        path = Path(worker.stdout.readline().strip())
        assert path.is_dir()
        assert leases.cleanup_orphan_audit_temp_dirs(root) == 0
        assert path.is_dir()
    finally:
        worker.communicate(timeout=15)
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 1
    assert not path.exists()


@linux_only
def test_orphan_cleanup_removes_owned_redacted_staging_only(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    code = (
        "import os,sys; from pathlib import Path; "
        "from xsgent.app.audit.temp_lease import AuditTempLease; "
        "lease=AuditTempLease(Path(sys.argv[1])); "
        "stage=Path(lease.name)/'.audit-redacted-synthetic'; "
        "stage.mkdir(mode=0o700); (stage/'0').write_bytes(b'synthetic redacted member'); "
        "print(lease.name,flush=True); os._exit(0)"
    )
    dead = Path(subprocess.check_output([sys.executable, "-c", code, str(root)], text=True).strip())
    archive_root = tmp_path / "audit-archives-v1"
    archive_root.mkdir()
    completed = archive_root / "keep.zip"
    completed.write_bytes(b"completed synthetic archive")
    assert leases.cleanup_orphan_audit_temp_dirs(root) == 1
    assert not dead.exists()
    assert completed.read_bytes() == b"completed synthetic archive"
