"""0046 U2a 单元测试：安全解压边界、下载 URL/SSRF 防护、受管安装探测与 install.sh。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from xsgent.app.update_lifecycle import detect_install_info

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_updater_module():
    spec = importlib.util.spec_from_file_location(
        "xsgent_bootstrap_updater", REPO_ROOT / "packaging" / "bootstrap" / "updater.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_tar(path: Path, entries: list[tuple[str, bytes, dict[str, object]]]) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data, meta in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = int(meta.get("mode", 0o644))  # type: ignore[arg-type]
            if meta.get("symlink"):
                info.type = tarfile.SYMTYPE
                info.linkname = str(meta["symlink"])
                info.size = 0
                tf.addfile(info)
            else:
                tf.addfile(info, io.BytesIO(data))


def test_safe_extract_bundle_accepts_valid_and_blocks_malicious_archives(tmp_path: Path) -> None:
    upd = _load_updater_module()

    good_tar = tmp_path / "good.tar.gz"
    _make_tar(
        good_tar,
        [
            ("xsgent-0.26.0/install.sh", b"#!/bin/sh\n", {"mode": 0o755}),
            ("xsgent-0.26.0/constraints.txt", b"click==8.1.8\n", {}),
            ("xsgent-0.26.0/xsgent-0.26.0-py3-none-any.whl", b"PK", {}),
            ("xsgent-0.26.0/bootstrap/launcher", b"#!/bin/sh\n", {"mode": 0o755}),
        ],
    )
    extracted = upd.safe_extract_bundle(good_tar, tmp_path / "out_ok")
    assert extracted.name == "xsgent-0.26.0"
    assert (extracted / "install.sh").is_file()

    # 路径穿越
    trav_tar = tmp_path / "trav.tar.gz"
    _make_tar(trav_tar, [("xsgent-0.26.0/../../evil.txt", b"x", {})])
    with pytest.raises(upd.UpdaterError, match="路径穿越"):
        upd.safe_extract_bundle(trav_tar, tmp_path / "out_trav")

    # 软链攻击
    sym_tar = tmp_path / "sym.tar.gz"
    _make_tar(sym_tar, [("xsgent-0.26.0/install.sh", b"", {"symlink": "/etc/passwd"})])
    with pytest.raises(upd.UpdaterError, match="软链"):
        upd.safe_extract_bundle(sym_tar, tmp_path / "out_sym")

    # setuid 位
    suid_tar = tmp_path / "suid.tar.gz"
    _make_tar(suid_tar, [("xsgent-0.26.0/install.sh", b"#!/bin/sh\n", {"mode": 0o4755})])
    with pytest.raises(upd.UpdaterError, match="setuid"):
        upd.safe_extract_bundle(suid_tar, tmp_path / "out_suid")

    # 非白名单文件
    extra_tar = tmp_path / "extra.tar.gz"
    _make_tar(extra_tar, [("xsgent-0.26.0/unexpected.bin", b"bad", {})])
    with pytest.raises(upd.UpdaterError, match="非白名单"):
        upd.safe_extract_bundle(extra_tar, tmp_path / "out_extra")


def test_validate_download_url_blocks_http_untrusted_and_ip_literals() -> None:
    upd = _load_updater_module()
    with pytest.raises(upd.UpdaterError, match="https"):
        upd.validate_download_url(
            "http://github.com/MGter/xStreamGent/releases/download/v1/a.tar.gz"
        )
    with pytest.raises(upd.UpdaterError, match="白名单"):
        upd.validate_download_url("https://evil.example.com/xsgent.tar.gz")
    with pytest.raises(upd.UpdaterError, match="IP"):
        upd.validate_download_url("https://127.0.0.1/xsgent.tar.gz")
    with pytest.raises(upd.UpdaterError, match="IP"):
        upd.validate_download_url("https://169.254.169.254/latest/meta-data")


def test_install_sh_managed_offline_check_preserves_xsgent_home(tmp_path: Path) -> None:
    bundle = tmp_path / "xsgent-0.26.0"
    (bundle / "bootstrap").mkdir(parents=True)
    (bundle / "xsgent-0.26.0-py3-none-any.whl").write_bytes(b"fake-wheel")
    (bundle / "requirements-base.txt").write_text("", encoding="utf-8")
    for fname in (
        "launcher",
        "updater.py",
        "supervisor.py",
        "trusted_keys.json",
        "xsgent-updater.service",
    ):
        src = REPO_ROOT / "packaging" / "bootstrap" / fname
        (bundle / "bootstrap" / fname).write_bytes(src.read_bytes())
    install_sh = bundle / "install.sh"
    install_sh.write_bytes((REPO_ROOT / "scripts" / "install.sh").read_bytes())
    os.chmod(install_sh, 0o755)

    fake_home = tmp_path / "home"
    xsgent_home = fake_home / ".xsgent"
    xsgent_home.mkdir(parents=True)
    sentinel = xsgent_home / "settings.toml"
    sentinel.write_text('user_name = "Alice"\n', encoding="utf-8")

    env = {
        **os.environ,
        "HOME": str(fake_home),
        "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
        "XSGENT_BIN_DIR": str(fake_home / ".local" / "bin"),
    }
    proc = subprocess.run(
        [str(install_sh), "--managed", "--offline-check-only"],
        cwd=bundle,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (fake_home / ".local" / "share" / "xsgent").exists()
    assert sentinel.read_text(encoding="utf-8") == 'user_name = "Alice"\n'


def test_detect_install_info_distinguishes_managed_vs_outside_executable(tmp_path: Path) -> None:
    root = tmp_path / "managed"
    ver_dir = root / "versions" / "0.25.1-abcdef123456"
    exe = ver_dir / ".venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    (root / "bootstrap").mkdir(parents=True)
    (root / "bootstrap" / "updater.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (ver_dir / "install-receipt.json").write_text(
        json.dumps({"install_mode": "managed", "version": "0.25.1", "channel": "stable"}),
        encoding="utf-8",
    )
    os.symlink("versions/0.25.1-abcdef123456", root / "current")

    managed = detect_install_info(managed_root=root, executable=exe, verified_lifecycle=True)
    assert managed.install_mode == "managed"
    assert managed.update_supported is True
    assert managed.version == "0.25.1"

    outside = detect_install_info(managed_root=root, executable=tmp_path / "other-python")
    assert outside.update_supported is False


def test_release_https_proxy_dns_does_not_expand_host_allowlist(monkeypatch) -> None:
    upd = _load_updater_module()
    monkeypatch.setattr(
        upd.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:3128"}
    )
    monkeypatch.setattr(upd.urllib.request, "proxy_bypass", lambda _host: False)

    def unresolved(*_args, **_kwargs):
        raise OSError("local DNS intentionally unavailable")

    monkeypatch.setattr(upd.socket, "getaddrinfo", unresolved)
    assert (
        upd.validate_download_url(
            "https://github.com/MGter/xStreamGent/releases/download/v1/a"
        ).hostname
        == "github.com"
    )
    with pytest.raises(upd.UpdaterError, match="白名单"):
        upd.validate_download_url("https://evil.example.com/a")
    monkeypatch.setattr(upd.urllib.request, "proxy_bypass", lambda _host: True)
    with pytest.raises(upd.UpdaterError, match="DNS"):
        upd.validate_download_url("https://github.com/MGter/xStreamGent/releases/download/v1/a")
