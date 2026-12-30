"""0046 U1a/U1b 单元测试：Release Manifest、Ed25519 离线签名/验签、轮子预检与 systemd 契约。"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_release_manifest_module():
    spec = importlib.util.spec_from_file_location(
        "release_manifest", REPO_ROOT / "scripts" / "release_manifest.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ed25519_sign_and_offline_verify_roundtrip(tmp_path: Path) -> None:
    rm = _load_release_manifest_module()
    priv_b64, key_entry = rm.generate_ed25519_keypair(key_id="test-key-2026")
    trusted = {"schema_version": 1, "keys": [key_entry]}

    bundle = tmp_path / "xsgent-0.26.0.tar.gz"
    bundle.write_bytes(b"fake-tarball-content")

    manifest = rm.build_manifest(
        version="0.26.0",
        tag="v0.26.0",
        commit="a" * 40,
        key_id="test-key-2026",
        release_sequence=42,
        assets=[
            {
                "kind": "linux-bundle",
                "name": bundle.name,
                "size_bytes": bundle.stat().st_size,
                "sha256": rm.sha256_file(bundle),
                "supported": True,
            }
        ],
    )
    sig = rm.sign_manifest(manifest, private_key_b64=priv_b64)

    matched = rm.verify_manifest_signature(
        manifest,
        sig,
        trusted,
        expected_repository=rm.DEFAULT_REPOSITORY,
        expected_channel="stable",
        min_release_sequence=42,
    )
    assert matched["key_id"] == "test-key-2026"


def test_offline_verify_rejects_tampering_downgrade_and_expired_key() -> None:
    rm = _load_release_manifest_module()
    priv_b64, key_entry = rm.generate_ed25519_keypair(
        key_id="test-key-2026", not_after="2026-06-01T00:00:00Z"
    )
    trusted = {"schema_version": 1, "keys": [key_entry]}
    manifest = rm.build_manifest(
        version="0.26.0",
        tag="v0.26.0",
        commit="b" * 40,
        key_id="test-key-2026",
        release_sequence=10,
        assets=[
            {
                "kind": "linux-bundle",
                "name": "xsgent-0.26.0.tar.gz",
                "size_bytes": 123,
                "sha256": "0" * 64,
                "supported": True,
            }
        ],
    )
    sig = rm.sign_manifest(manifest, private_key_b64=priv_b64)

    # 1. 篡改版本
    tampered = {**manifest, "version": "0.99.0"}
    with pytest.raises(rm.ManifestError, match="摘要"):
        rm.verify_manifest_signature(tampered, sig, trusted, now=datetime(2026, 5, 1, tzinfo=UTC))

    # 2. release_sequence 回退/重放
    with pytest.raises(rm.ManifestError, match="回退"):
        rm.verify_manifest_signature(
            manifest,
            sig,
            trusted,
            min_release_sequence=11,
            now=datetime(2026, 5, 1, tzinfo=UTC),
        )

    # 3. 公钥过期
    with pytest.raises(rm.ManifestError, match="已过期"):
        rm.verify_manifest_signature(manifest, sig, trusted, now=datetime(2026, 7, 1, tzinfo=UTC))

    # 4. 协议版本高于当前 updater
    future_manifest = {**manifest, "minimum_updater_protocol": 99}
    future_sig = rm.sign_manifest(future_manifest, private_key_b64=priv_b64)
    with pytest.raises(rm.ManifestError, match="协议版本"):
        rm.verify_manifest_signature(
            future_manifest,
            future_sig,
            trusted,
            now=datetime(2026, 5, 1, tzinfo=UTC),
            updater_protocol=1,
        )


def test_preflight_wheel_hashes_enforces_hashes_and_blocks_sdist(tmp_path: Path) -> None:
    rm = _load_release_manifest_module()
    good = tmp_path / "requirements-base.txt"
    good.write_text(
        f"click==8.1.8 \\\n    --hash=sha256:{'a' * 64}\n",
        encoding="utf-8",
    )
    report = rm.preflight_wheel_hashes([good])
    assert report["package_count"] == 1

    no_hash = tmp_path / "requirements-nohash.txt"
    no_hash.write_text("click==8.1.8\n", encoding="utf-8")
    with pytest.raises(rm.ManifestError, match="缺少 sha256"):
        rm.preflight_wheel_hashes([no_hash])

    sdist = tmp_path / "requirements-sdist.txt"
    sdist.write_text(
        f"foo @ https://example.com/foo-1.0.tar.gz --hash=sha256:{'b' * 64}\n",
        encoding="utf-8",
    )
    with pytest.raises(rm.ManifestError, match="未授权源码包"):
        rm.preflight_wheel_hashes([sdist])
    allowed_report = rm.preflight_wheel_hashes([sdist], allow_sdist_packages={"foo"})
    assert allowed_report["allow_sdist_packages"] == ["foo"]


def test_systemd_updater_unit_contract_is_argless_oneshot_without_partof() -> None:
    unit = (REPO_ROOT / "packaging" / "bootstrap" / "xsgent-updater.service").read_text(
        encoding="utf-8"
    )
    assert "Type=oneshot" in unit
    assert "ExecStart=%h/.local/share/xsgent/bootstrap/updater.py execute-pending" in unit
    # 关键审查项 3：绝不声明 PartOf= / BindsTo= xsgent-web.service
    for line in unit.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert not stripped.startswith("PartOf=")
        assert not stripped.startswith("BindsTo=")


def test_preview_workflow_manual_draft_and_independent_sequence() -> None:
    workflow = (REPO_ROOT / ".github/workflows/preview-release.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "schedule:" not in workflow and "cron:" not in workflow
    assert 'SEQ="$GITHUB_RUN_NUMBER"' in workflow
    assert "--prerelease --draft" in workflow
    assert '--rollback-safe-to-commit "${ROLLBACK_SAFE_TO_COMMIT}"' in workflow
    assert "compatibility_verified" in workflow
