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
        json.dumps(
            {
                "install_mode": "managed",
                "version": "0.25.1",
                "channel": "stable",
                "commit": "e" * 40,
            }
        ),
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
        begin_shutdown=lambda: None,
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
    with pytest.raises(UpdateError, match="签名公钥"):
        svc.request_install(target_tag="v0.26.0", expected_revision=0, operation_id="no")
    with pytest.raises(UpdateError, match="签名公钥"):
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


def test_normalize_update_proxy_url_valid_and_invalid() -> None:
    from xsgent.app.update import normalize_update_proxy_url

    assert normalize_update_proxy_url("") == ""
    assert normalize_update_proxy_url("  ") == ""
    assert normalize_update_proxy_url("http://127.0.0.1:7890/") == "http://127.0.0.1:7890"
    assert normalize_update_proxy_url("https://[::1]:8443") == "https://[::1]:8443"

    for bad in [
        "http://Proxy.Local:8080",
        "http://192.0.2.1:8080",
        "http://user:pass@127.0.0.1:7890",
        "socks5://127.0.0.1:1080",
        "http://127.0.0.1:7890/path",
        "http://127.0.0.1:7890?a=1",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
    ]:
        with pytest.raises(UpdateError) as exc:
            normalize_update_proxy_url(bad)
        assert exc.value.code == "invalid_proxy"


def test_installed_versions_list_and_request_switch(tmp_path: Path) -> None:
    svc, _, _, root = _make_managed_service(tmp_path)
    for dirname, ver, channel, commit in [
        ("0.24.0-old", "0.24.0", "stable", "11111111"),
        ("0.26.0-new", "0.26.0", "stable", "22222222"),
    ]:
        vdir = root / "versions" / dirname
        (vdir / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
        (vdir / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        (vdir / "install-receipt.json").write_text(
            json.dumps(
                {
                    "install_mode": "managed",
                    "version": ver,
                    "tag": f"v{ver}",
                    "channel": channel,
                    "commit": commit,
                    "installed_at": "2026-12-29T00:00:00Z",
                    "rollback_safe_to": "0.25.1" if ver == "0.26.0" else "",
                }
            ),
            encoding="utf-8",
        )

    st = svc.status()
    dirs = [item["dir"] for item in st["installedVersions"]]
    assert "0.26.0-new" in dirs
    assert "0.24.0-old" in dirs
    old_item = next(item for item in st["installedVersions"] if item["dir"] == "0.24.0-old")
    new_item = next(item for item in st["installedVersions"] if item["dir"] == "0.26.0-new")
    assert old_item["switchSafe"] is False
    assert new_item["switchSafe"] is True

    with pytest.raises(UpdateError) as exc:
        svc.request_switch(
            target_dir="0.24.0-old",
            expected_revision=st["stateRevision"],
            operation_id="op-sw-1",
            allow_incompatible=False,
        )
    assert exc.value.code == "incompatible_data"

    out = svc.request_switch(
        target_dir="0.26.0-new",
        expected_revision=st["stateRevision"],
        operation_id="op-sw-2",
    )
    assert out["pendingAction"] == "switch"
    assert out["targetTag"] == "v0.26.0"

    replay = svc.request_switch(
        target_dir="0.26.0-new",
        expected_revision=st["stateRevision"],
        operation_id="op-sw-2",
    )
    assert replay["idempotentReplay"] is True


def test_preview_channel_signed_check_and_install(tmp_path: Path) -> None:
    rm = _load_release_manifest_module()
    svc, _, _, root = _make_managed_service(tmp_path)
    key_id = "k-preview-2026"
    priv_b64, key_entry = rm.generate_ed25519_keypair(key_id=key_id)
    (root / "bootstrap" / "trusted_keys.json").write_text(
        json.dumps({"schema_version": 1, "keys": [key_entry]}),
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 1,
        "key_id": key_id,
        "repository": "MGter/xStreamGent",
        "repository_id": 1511464444,
        "version": "0.25.1",
        "tag": "v0.25.1-preview.20261230",
        "commit": "b" * 40,
        "channel": "preview",
        "release_sequence": 20261230,
        "published_at": "2026-12-30T02:00:00Z",
        "minimum_updater_protocol": 1,
        "data_compatibility": {
            "sessions_schema": 1,
            "settings_schema": 1,
            "downgrade_safe_to": "0.25.1",
            "downgrade_safe_to_commit": "e" * 40,
        },
        "assets": [
            {
                "name": "xsgent-0.25.1.tar.gz",
                "kind": "linux-bundle",
                "supported": True,
                "size_bytes": 1234,
                "sha256": "c" * 64,
            }
        ],
    }
    signature = rm.sign_manifest(manifest, private_key_b64=priv_b64)
    checked = svc.check(channel="preview", manifest=manifest, signature=signature)
    assert checked["previewReleaseFound"] is True
    assert checked["previewUpdateAvailable"] is True
    assert checked["previewCandidate"]["tag"] == "v0.25.1-preview.20261230"
    assert checked["previewCandidate"]["verified"] is True

    installed = svc.request_install(
        target_tag="v0.25.1-preview.20261230",
        channel="preview",
        expected_revision=checked["stateRevision"],
        operation_id="op-preview-1",
        proxy_url="http://127.0.0.1:7890",
    )
    assert installed["pendingAction"] == "install_preview"
    assert installed["proxyUrl"] == "http://127.0.0.1:7890"
    tx = json.loads((root / "update" / "transaction.json").read_text(encoding="utf-8"))
    assert tx["target_channel"] == "preview"
    assert tx["pending_action"] == "install_preview"
    # Simulate completed preview without using real session data.
    tx.update(state="committed", pending_action="")
    svc._save_tx(tx)
    (root / "update" / "preview-high-water.json").write_text(json.dumps({"sequence": 20261230}))
    checked_again = svc.check(channel="preview", manifest=manifest, signature=signature)
    assert checked_again["previewUpdateAvailable"] is False
    with pytest.raises(UpdateError, match="已安装、已处理"):
        svc.request_install(
            target_tag=manifest["tag"],
            channel="preview",
            expected_revision=checked_again["stateRevision"],
            operation_id="preview-replay",
        )


def test_managed_dev_check_and_install_with_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app import update

    svc, _, _, root = _make_managed_service(tmp_path)
    seen_proxy: list[str] = []
    sha = "a" * 40

    def fake_latest_master(branch: str = "master", *, proxy_url: str = "") -> dict[str, object]:
        seen_proxy.append(proxy_url)
        return {
            "branch": branch,
            "sha": sha,
            "shortSha": sha[:7],
            "message": "feat: test dev commit",
            "committedAt": "2026-12-30T00:00:00Z",
            "verified": False,
        }

    monkeypatch.setattr(update, "_latest_master_commit", fake_latest_master)
    checked = svc.dev_check(branch="master", proxy_url="http://127.0.0.1:7890/")
    assert seen_proxy == ["http://127.0.0.1:7890"]
    assert checked["devCandidate"]["sha"] == sha

    with pytest.raises(UpdateError) as exc:
        svc.request_dev_install(
            target_sha=sha,
            expected_revision=checked["stateRevision"],
            operation_id="op-dev-1",
            allow_unverified_dev=False,
        )
    assert exc.value.code == "dev_opt_in_required"

    with pytest.raises(UpdateError) as wrong_sha:
        svc.request_dev_install(
            target_sha="b" * 40,
            expected_revision=checked["stateRevision"],
            operation_id="wrong-sha",
            allow_unverified_dev=True,
        )
    assert wrong_sha.value.code == "candidate_mismatch"

    out = svc.request_dev_install(
        target_sha=sha,
        expected_revision=checked["stateRevision"],
        operation_id="op-dev-2",
        allow_unverified_dev=True,
        proxy_url="http://127.0.0.1:7890",
    )
    assert out["pendingAction"] == "install_dev"
    assert out["proxyUrl"] == "http://127.0.0.1:7890"
    tx = json.loads((root / "update" / "transaction.json").read_text(encoding="utf-8"))
    assert tx["target_sha"] == sha
    assert tx["proxy_url"] == "http://127.0.0.1:7890"


def test_git_dev_sync_clean_dirty_and_wrong_branch(tmp_path: Path) -> None:
    import subprocess

    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    pusher = tmp_path / "pusher"

    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "clone", str(origin), str(pusher))
    git(pusher, "config", "user.email", "dev@example.com")
    git(pusher, "config", "user.name", "Dev")
    git(pusher, "checkout", "-b", "master")
    (pusher / "pyproject.toml").write_text("[project]\nname='xsgent'\n", encoding="utf-8")
    git(pusher, "add", "pyproject.toml")
    git(pusher, "commit", "-m", "init master")
    git(pusher, "push", "-u", "origin", "master")

    git(tmp_path, "clone", "-b", "master", str(origin), str(work))
    git(work, "config", "user.email", "dev@example.com")
    git(work, "config", "user.name", "Dev")

    (pusher / "hello.txt").write_text("v2\n", encoding="utf-8")
    git(pusher, "add", "hello.txt")
    git(pusher, "commit", "-m", "feat: new commit")
    git(pusher, "push", "origin", "master")

    svc = UpdateService(managed_root=tmp_path / "managed", git_repo=work)
    status = svc.status()
    assert status["gitDev"]["available"] is True
    assert status["gitDev"]["canSync"] is False
    with pytest.raises(UpdateError) as origin_error:
        svc.dev_check(branch="master")
    assert origin_error.value.code == "untrusted_origin"
    with pytest.raises(UpdateError) as direct:
        svc.request_git_sync(branch="master", run_uv_sync=True, allow_unverified_dev=True)
    assert direct.value.code == "source_requires_supervisor"
    assert not (work / "hello.txt").exists()


def test_stable_sequence_does_not_inherit_preview_sequence(tmp_path: Path) -> None:
    svc, manifest, signature, _root = _make_managed_service(tmp_path)
    tx = svc._load_tx()
    tx.update(target_channel="preview", target_sequence=20261230)
    svc._save_tx(tx)
    checked = svc.check(manifest=manifest, signature=signature)
    assert checked["updateAvailable"] is True
    assert checked["candidate"]["releaseSequence"] == 5


def test_old_bootstrap_blocks_new_channel_transactions(tmp_path: Path, monkeypatch) -> None:
    svc, _, _, _root = _make_managed_service(tmp_path)
    monkeypatch.setattr(svc, "_supports_channels", lambda: False)
    with pytest.raises(UpdateError) as exc:
        svc.request_dev_install(
            target_sha="a" * 40,
            expected_revision=0,
            operation_id="old-bootstrap",
            allow_unverified_dev=True,
        )
    assert exc.value.code == "supervisor_upgrade_required"
    assert not svc.status()["supportsChannels"]


def test_github_http_error_formats_rate_limit_and_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error
    import urllib.request
    from datetime import UTC, datetime
    from email.message import Message

    from xsgent.app import update

    reset_ts = int(datetime.now(UTC).timestamp()) + 1800
    expected_hhmm = datetime.fromtimestamp(reset_ts, tz=UTC).astimezone().strftime("%H:%M")

    class _RaisingOpener:
        def __init__(self, code: int, headers_dict: dict[str, str], body: bytes) -> None:
            self._code = code
            self._headers_dict = headers_dict
            self._body = body

        def open(self, *_args: object, **_kwargs: object) -> object:
            hdrs = Message()
            for k, v in self._headers_dict.items():
                hdrs[k] = v
            raise urllib.error.HTTPError(
                "https://api.github.com/repos/MGter/xStreamGent/commits/master",
                self._code,
                "Forbidden",
                hdrs,
                io.BytesIO(self._body),
            )

    rate_limit_body = (
        b'{"message":"API rate limit exceeded for 203.0.113.10. '
        b'(But here\'s the good news...)"}'
    )
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a, **_kw: _RaisingOpener(
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_ts)},
            rate_limit_body,
        ),
    )
    with pytest.raises(UpdateError) as exc:
        update._latest_master_commit("master")
    assert exc.value.code == "dev_check_failed"
    assert "GitHub API 限流" in str(exc.value)
    assert expected_hhmm in str(exc.value)
    assert "git ls-remote" in str(exc.value)

    with pytest.raises(UpdateError) as rel_exc:
        update._latest_release_metadata()
    assert rel_exc.value.code == "network_error"
    assert "GitHub API 限流" in str(rel_exc.value)
    assert "git ls-remote" not in str(rel_exc.value)

    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a, **_kw: _RaisingOpener(403, {}, b'{"message":"Resource not accessible"}'),
    )
    with pytest.raises(UpdateError) as msg_exc:
        update._latest_master_commit("master")
    assert "HTTP 403：Resource not accessible" in str(msg_exc.value)


def test_latest_master_commit_via_git_parses_sha_and_isolates_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import subprocess

    from xsgent.app import update

    captured: dict[str, object] = {}
    sha = "c" * 40

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f"{sha}\trefs/heads/master\n",
            stderr="",
        )

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:30809")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:30809")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/git")
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = update._latest_master_commit_via_git("master", proxy_url="http://127.0.0.1:7890/")
    assert result["sha"] == sha
    assert result["shortSha"] == sha[:7]
    assert result["source"] == "git_ls_remote"
    assert result["message"] == ""
    cmd = captured["cmd"]
    env = captured["env"]
    assert isinstance(cmd, list)
    assert isinstance(env, dict)
    assert "http.proxy=http://127.0.0.1:7890" in cmd
    assert "https.proxy=http://127.0.0.1:7890" in cmd
    assert "protocol.allow=never" in cmd
    assert "protocol.https.allow=always" in cmd
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 128, stdout="", stderr="fatal: unable to access repo\n"
        ),
    )
    with pytest.raises(UpdateError) as err:
        update._latest_master_commit_via_git("master")
    assert err.value.code == "dev_check_failed"
    assert "unable to access repo" in str(err.value)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="not-a-sha\n", stderr=""),
    )
    with pytest.raises(UpdateError) as bad_sha:
        update._latest_master_commit_via_git("master")
    assert bad_sha.value.code == "dev_check_failed"


def test_managed_dev_check_supports_optional_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app import update

    svc, _, _, _root = _make_managed_service(tmp_path)
    sha = "d" * 40
    called: list[tuple[str, str]] = []

    def fake_git(branch: str = "master", *, proxy_url: str = "") -> dict[str, object]:
        called.append((branch, proxy_url))
        return {
            "branch": branch,
            "sha": sha,
            "shortSha": sha[:7],
            "message": "",
            "committedAt": "",
            "verified": False,
            "source": "git_ls_remote",
        }

    monkeypatch.setattr(update, "_latest_master_commit_via_git", fake_git)
    checked = svc.dev_check(
        branch="master", proxy_url="http://127.0.0.1:7890", source="git_ls_remote"
    )
    assert called == [("master", "http://127.0.0.1:7890")]
    assert checked["devCandidate"]["sha"] == sha
    assert checked["devCandidate"]["source"] == "git_ls_remote"

    with pytest.raises(UpdateError) as bad_src:
        svc.dev_check(branch="master", source="unknown")
    assert bad_src.value.code == "invalid_argument"


def test_normalize_dev_branch_and_list_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess

    from xsgent.app import update

    assert update.normalize_dev_branch("") == "master"
    assert update.normalize_dev_branch("feat/windows-desktop-packaging") == (
        "feat/windows-desktop-packaging"
    )
    assert update.normalize_dev_branch("release/v0.42.0") == "release/v0.42.0"
    for bad in (
        "-upload-pack=evil",
        "foo..bar",
        "refs/heads/master",
        "feat/.hidden",
        "feat/bar.lock",
        "a//b",
        "a/b/",
        "bad name",
    ):
        with pytest.raises(UpdateError) as err:
            update.normalize_dev_branch(bad)
        assert err.value.code == "invalid_argument"

    sha_m = "1" * 40
    sha_f = "2" * 40
    sha_x = "3" * 40
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/git")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                f"{sha_x}\trefs/heads/fix/dot-harness-review\n"
                f"{sha_f}\trefs/heads/feat/windows-desktop-packaging\n"
                f"{sha_m}\trefs/heads/master\n"
                f"{sha_m}\trefs/heads/invalid..name\n"
            ),
            stderr="",
        ),
    )

    svc, _, _, _root = _make_managed_service(tmp_path)
    out = svc.dev_branches(source="git_ls_remote")
    assert out["source"] == "git_ls_remote"
    assert out["defaultBranch"] == "master"
    assert [b["name"] for b in out["branches"]] == [
        "master",
        "feat/windows-desktop-packaging",
        "fix/dot-harness-review",
    ]
    assert out["branches"][0]["sha"] == sha_m
    assert out["branches"][1]["shortSha"] == sha_f[:7]

    with pytest.raises(UpdateError) as remote_err:
        svc.dev_branches(
            source="git_ls_remote",
            proxy_url="http://127.0.0.1:7890",
            client_ip="198.51.100.20",
        )
    assert remote_err.value.code == "forbidden_remote"


def test_managed_dev_custom_branch_check_install_and_bootstrap_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app import update

    svc, _, _, root = _make_managed_service(tmp_path)
    branch = "feat/windows-desktop-packaging"
    sha = "f" * 40

    monkeypatch.setattr(
        update,
        "_latest_master_commit_via_git",
        lambda br="master", *, proxy_url="": {
            "branch": br,
            "sha": sha,
            "shortSha": sha[:7],
            "message": "",
            "committedAt": "",
            "verified": False,
            "source": "git_ls_remote",
        },
    )
    checked = svc.dev_check(branch=branch, source="git_ls_remote")
    assert checked["devCandidate"]["branch"] == branch
    assert checked["devCandidate"]["sha"] == sha
    assert checked["supportsDevBranches"] is True

    # 分支不匹配拒绝
    with pytest.raises(UpdateError) as mismatch:
        svc.request_dev_install(
            target_sha=sha,
            branch="master",
            expected_revision=checked["stateRevision"],
            operation_id="op-branch-mismatch",
            allow_unverified_dev=True,
        )
    assert mismatch.value.code == "candidate_mismatch"

    # 旧固定 bootstrap 不支持非 master 分支部署
    monkeypatch.setattr(svc, "_supports_dev_branches", lambda: False)
    with pytest.raises(UpdateError) as old_sup:
        svc.request_dev_install(
            target_sha=sha,
            branch=branch,
            expected_revision=checked["stateRevision"],
            operation_id="op-branch-old-sup",
            allow_unverified_dev=True,
        )
    assert old_sup.value.code == "supervisor_upgrade_required"

    # 新 bootstrap 允许部署指定分支并写入 target_branch
    monkeypatch.setattr(svc, "_supports_dev_branches", lambda: True)
    out = svc.request_dev_install(
        target_sha=sha,
        branch=branch,
        expected_revision=checked["stateRevision"],
        operation_id="op-branch-ok",
        allow_unverified_dev=True,
    )
    assert out["pendingAction"] == "install_dev"
    tx = json.loads((root / "update" / "transaction.json").read_text(encoding="utf-8"))
    assert tx["target_branch"] == branch
    assert tx["target_sha"] == sha
