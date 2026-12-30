"""0046 U4 单元测试：UpdateService CAS/幂等/本机与远端授权、Web RPC、/api/update/health 与 CLI。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from starlette.testclient import TestClient

from xsgent.app.update import UpdateError, UpdateService
from xsgent.cli import main as cli_main
from xsgent.web.hub_types import Client, HubError
from xsgent.web.ops import build_router
from xsgent.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_release_manifest_module():
    spec = importlib.util.spec_from_file_location(
        "release_manifest_web_test", REPO_ROOT / "scripts" / "release_manifest.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_managed_service(tmp_path: Path):
    rm = _load_release_manifest_module()
    root = tmp_path / "managed"
    ver_dir = root / "versions" / "0.25.1-aaa"
    exe = ver_dir / ".venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    (ver_dir / "install-receipt.json").write_text(
        json.dumps({"install_mode": "managed", "version": "0.25.1", "channel": "stable"}),
        encoding="utf-8",
    )
    prev_dir = root / "versions" / "0.25.0-prev"
    prev_dir.mkdir(parents=True)
    (prev_dir / "install-receipt.json").write_text(
        json.dumps({"install_mode": "managed", "version": "0.25.0", "channel": "stable"}),
        encoding="utf-8",
    )
    os.symlink("versions/0.25.1-aaa", root / "current")
    os.symlink("versions/0.25.0-prev", root / "previous")

    priv_b64, key_entry = rm.generate_ed25519_keypair(key_id="k-2026")
    trusted = {"schema_version": 1, "keys": [key_entry]}
    (root / "bootstrap").mkdir(parents=True)
    (root / "bootstrap" / "updater.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (root / "bootstrap" / "trusted_keys.json").write_text(json.dumps(trusted), encoding="utf-8")

    manifest = rm.build_manifest(
        version="0.26.0",
        tag="v0.26.0",
        commit="c" * 40,
        key_id="k-2026",
        release_sequence=5,
        assets=[
            {
                "kind": "linux-bundle",
                "name": "xsgent-0.26.0.tar.gz",
                "size_bytes": 512,
                "sha256": "1" * 64,
                "supported": True,
            }
        ],
    )
    sig = rm.sign_manifest(manifest, private_key_b64=priv_b64)
    svc = UpdateService(managed_root=root, executable=exe, verified_lifecycle=True)
    return svc, manifest, sig, root


def test_update_service_check_cas_idempotency_and_remote_policy(tmp_path: Path) -> None:
    svc, manifest, sig, root = _make_managed_service(tmp_path)

    checked = svc.check(manifest=manifest, signature=sig, client_ip="127.0.0.1")
    assert checked["updateAvailable"] is True
    assert checked["state"] == "available"
    assert checked["canMutate"] is True
    rev = checked["stateRevision"]

    # 1. 远端客户端默认只读，禁止写操作
    remote_status = svc.status(client_ip="198.51.100.20")
    assert remote_status["canMutate"] is False
    with pytest.raises(UpdateError, match="远端") as exc_remote:
        svc.request_install(
            target_tag="v0.26.0",
            expected_revision=rev,
            operation_id="op-remote-1",
            client_ip="198.51.100.20",
            trigger_systemd=False,
        )
    assert exc_remote.value.code == "forbidden_remote"

    # 2. CAS 版本冲突被拦截
    with pytest.raises(UpdateError, match="状态已变更") as exc_cas:
        svc.request_install(
            target_tag="v0.26.0",
            expected_revision=rev + 99,
            operation_id="op-cas-1",
            client_ip="127.0.0.1",
            trigger_systemd=False,
        )
    assert exc_cas.value.code == "revision_conflict"

    # 3. 候选快照不匹配被拦截
    with pytest.raises(UpdateError, match="不匹配") as exc_cand:
        svc.request_install(
            target_tag="v9.9.9",
            expected_revision=rev,
            operation_id="op-cand-1",
            client_ip="127.0.0.1",
            trigger_systemd=False,
        )
    assert exc_cand.value.code == "candidate_mismatch"

    # 4. 本机回环请求成功写入事务，且相同 operation_id 幂等重放
    installed = svc.request_install(
        target_tag="v0.26.0",
        expected_revision=rev,
        operation_id="op-local-1",
        client_ip="127.0.0.1",
        trigger_systemd=False,
    )
    assert installed["pendingAction"] == "install"
    replay = svc.request_install(
        target_tag="v0.26.0",
        expected_revision=rev,
        operation_id="op-local-1",
        client_ip="127.0.0.1",
        trigger_systemd=False,
    )
    assert replay["idempotentReplay"] is True

    # 5. 显式开启 policy.json 后远端允许取消
    (root / "update" / "policy.json").write_text(
        json.dumps({"allow_remote_update": True}), encoding="utf-8"
    )
    canceled = svc.request_cancel(
        expected_revision=installed["stateRevision"],
        operation_id="op-cancel-1",
        client_ip="198.51.100.20",
    )
    assert canceled["state"] == "idle"
    assert canceled["pendingAction"] == ""


@pytest.mark.asyncio
async def test_web_update_ops_router_and_health_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, manifest, sig, root = _make_managed_service(tmp_path)
    svc.check(manifest=manifest, signature=sig, client_ip="127.0.0.1")

    router = build_router()
    for name in (
        "update.status",
        "update.check",
        "update.install",
        "update.cancel",
        "update.rollback",
    ):
        assert router.get(name) is not None

    fake_hub = SimpleNamespace(update_service=svc)
    local_client = Client(client_ip="127.0.0.1")
    remote_client = Client(client_ip="203.0.113.5")

    st_op = router.get("update.status")
    assert st_op is not None
    status_res = await st_op.handler(fake_hub, local_client, st_op.req_model())
    assert status_res["state"] == "available"

    inst_op = router.get("update.install")
    assert inst_op is not None
    with pytest.raises(HubError, match="远端"):
        await inst_op.handler(
            fake_hub,
            remote_client,
            inst_op.req_model(
                targetTag="v0.26.0",
                expectedRevision=status_res["stateRevision"],
                operationId="web-remote-deny",
            ),
        )

    # 验证 /api/update/health 端点（回环可读）
    monkeypatch.setenv("XSGENT_MANAGED_ROOT", str(root))
    stub_hub = SimpleNamespace(
        network_policy=None,
        read_cache=None,
        views={},
        store=SimpleNamespace(exists=lambda _: False),
        start=lambda: None,
        aclose=lambda: None,
    )

    async def _noop_aclose() -> None:
        return None

    stub_hub.aclose = _noop_aclose
    app = create_app(stub_hub, token="t" * 40)  # type: ignore[arg-type]
    with TestClient(app, client=("127.0.0.1", 50000)) as tc:
        resp = tc.get("/api/update/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["writable"] is True


def test_cli_install_info_and_update_status_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_MANAGED_ROOT", str(tmp_path / "empty-managed"))
    runner = CliRunner()
    res1 = runner.invoke(cli_main, ["install-info", "--json"])
    assert res1.exit_code == 0, res1.output
    data1 = json.loads(res1.output)
    assert "installMode" in data1
    assert "updateSupported" in data1

    res2 = runner.invoke(cli_main, ["update", "status", "--json"])
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.output)
    assert data2["state"] == "idle"


def test_production_install_and_rollback_remain_blocked_until_lifecycle_is_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _, _, root = _make_managed_service(tmp_path)
    svc.verified_lifecycle = False
    # Actual application entry is read-only, regardless of remote opt-in.
    monkeypatch.setenv("XSGENT_ALLOW_REMOTE_UPDATE", "1")
    status = svc.status(client_ip="127.0.0.1")
    assert status["install"]["installMode"] == "managed"
    assert status["canMutate"] is False
    with pytest.raises(UpdateError, match="生命周期验收"):
        svc.request_install(target_tag="v0.26.0", expected_revision=0, operation_id="no")
    with pytest.raises(UpdateError, match="生命周期验收"):
        svc.request_rollback(expected_revision=0, operation_id="no")
    assert not (root / "update" / "transaction.json").exists()


def test_public_release_query_is_informational_and_no_release_is_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app import update

    svc = UpdateService(managed_root=tmp_path)
    monkeypatch.setattr(update, "_latest_release_metadata", lambda: None)
    status = svc.check()
    assert status["releaseFound"] is False
    assert status["updateAvailable"] is False
    monkeypatch.setattr(
        update,
        "_latest_release_metadata",
        lambda: {"tag_name": "v99.0.0", "published_at": "2026-12-30"},
    )
    status = svc.check()
    assert status["releaseFound"] is True
    assert status["updateAvailable"] is True
    assert status["candidate"]["verified"] is False
    assert status["canMutate"] is False
    assert not (tmp_path / "update" / "transaction.json").exists()
