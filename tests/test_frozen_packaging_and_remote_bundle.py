"""回归测试：PyInstaller 冻结打包完整性、远端宿主打包校验与相关路径修复。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.remote import bundle
from xsgent.remote.client import PASSWORD_ENV, RemoteWorkspace, run_ssh_askpass
from xsgent.remote.protocol import RemoteError
from xsgent.remote.target import RemoteTarget

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_windows_spec_includes_python_sources_and_pydantic_metadata() -> None:
    """xsgent.spec 必须随附 .py 源码与 pydantic 元数据，供桌面端打包远端宿主。"""
    spec_text = (REPO_ROOT / "packaging" / "windows" / "xsgent.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("xsgent", include_py_files=True)' in spec_text
    assert 'copy_metadata("pydantic")' in spec_text
    assert 'collect_data_files("tzdata")' in spec_text
    assert 'collect_submodules("tzdata")' in spec_text

    ps1_text = (REPO_ROOT / "scripts" / "build-windows.ps1").read_text(encoding="utf-8")
    assert r"dist\windows\xSgent\_internal\xsgent\remote\host.py" in ps1_text


def test_package_files_rejects_missing_remote_host_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """若运行目录里只有静态资源而缺少 .py 源码，_package_files 必须立即报错而非静默打包。"""
    fake_pkg = tmp_path / "xsgent"
    (fake_pkg / "web").mkdir(parents=True)
    (fake_pkg / "web" / "index.html").write_text("<html></html>", encoding="utf-8")

    monkeypatch.setattr(bundle.xsgent, "__file__", str(fake_pkg / "__init__.py"))
    with pytest.raises(RemoteError, match=r"xsgent/remote/host\.py"):
        bundle._package_files()


def test_host_command_enables_safe_path_against_cwd_shadowing() -> None:
    """远端启动命令必须启用 PYTHONSAFEPATH=1 与 -P，防止 ~ 下同名目录遮蔽 PYTHONPATH。"""
    dep = bundle.Deployment("/usr/bin/python3.12", "/home/u/.cache/xsgent-host/app-1", ())
    cmd = dep.host_command("~")
    assert "PYTHONSAFEPATH=1" in cmd
    assert " -P -m xsgent.remote.host" in cmd


def test_windows_frozen_askpass_uses_internal_helper_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Windows 冻结模式下 askpass.cmd 应调用 --ssh-askpass，而非让 exe 执行 askpass.py。"""
    monkeypatch.setattr("xsgent.remote.client._is_windows", lambda: True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\xSgent\xSgent.exe")

    client = RemoteWorkspace(
        RemoteTarget(host="devbox", user="dev", port=22, path="~"),
        password="s3cr3t-!%&",
    )
    try:
        env = client._ssh_env()
        askpass = Path(env["SSH_ASKPASS"])
        assert askpass.name == "askpass.cmd"
        content = askpass.read_text(encoding="utf-8")
        assert '"C:\\Apps\\xSgent\\xSgent.exe" --ssh-askpass' in content
        assert "askpass.py" not in content
        assert not (askpass.parent / "askpass.py").exists()
    finally:
        client.close()

    monkeypatch.setenv(PASSWORD_ENV, "s3cr3t-!%&")
    assert run_ssh_askpass() == 0
    assert capsys.readouterr().out == "s3cr3t-!%&\n"


def test_launcher_dispatches_ssh_askpass_as_internal_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """xsgent-cli.exe 调用 --ssh-askpass 时也应走内部 helper，不误入 Click CLI。"""
    launcher_path = REPO_ROOT / "packaging" / "windows" / "launcher.py"
    spec = importlib.util.spec_from_file_location("test_xsgent_launcher_askpass", launcher_path)
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)

    called: list[list[str]] = []

    def fake_desktop_main(argv: list[str]) -> int:
        called.append(argv)
        return 0

    monkeypatch.setattr("xsgent.desktop.app.main", fake_desktop_main)
    rc = launcher.dispatch(["--ssh-askpass"], executable=r"C:\Apps\xSgent\xsgent-cli.exe")
    assert rc == 0
    assert called == [["--ssh-askpass"]]


def test_desktop_app_main_dispatches_ssh_askpass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """xsgent.desktop.app.main(['--ssh-askpass']) 应直接输出密码并返回 0。"""
    from xsgent.desktop import app as desktop_app

    monkeypatch.setattr(desktop_app, "_ensure_streams", lambda *, prefer_log: None)
    monkeypatch.setenv(PASSWORD_ENV, "pw-42")
    assert desktop_app.main(["--ssh-askpass"]) == 0
    assert capsys.readouterr().out == "pw-42\n"


async def test_web_hello_asset_version_points_to_real_static_dir() -> None:
    """web/ops/sessions.py 的 static_dir 应指向 xsgent/web/static，assetVersion 不应恒为 0。"""
    from types import SimpleNamespace

    from xsgent.web.ops.sessions import handle_hello
    from xsgent.web.protocol import HelloRequest

    hub: Any = SimpleNamespace(
        root=REPO_ROOT,
        settings=SimpleNamespace(user_name="tester"),
    )
    res = await handle_hello(hub, None, HelloRequest())  # type: ignore[arg-type]
    assert len(res["assetVersion"]) == 16
    assert int(res["assetVersion"], 16) > 0


def test_telemetry_harness_fingerprint_safe_when_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """冻结模式下 harness_fingerprint 不应访问 repo_root/.git 或因浅路径越界。"""
    from xsgent.agent import telemetry

    telemetry._cached_harness_fingerprint.cache_clear()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    try:
        fp = telemetry.harness_fingerprint()
        assert fp["harness_git_sha"] is None
        assert fp["harness_dirty"] is False
    finally:
        telemetry._cached_harness_fingerprint.cache_clear()
