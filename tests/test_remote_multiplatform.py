"""测试：远端多平台（Linux/macOS/Windows）探测、平台记忆、路径序列化与目录浏览。"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

import pytest

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import SessionStore
from xsgent.remote import bundle
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.protocol import RemoteError, RemotePlatformRequiredError, policy_to_json
from xsgent.remote.target import RemoteTarget
from xsgent.web.hub import Hub
from xsgent.web.ops.remote import handle_remote_connect
from xsgent.web.protocol import RemoteConnectRequest


def test_remote_workspace_formats_posix_paths_even_from_backslashes() -> None:
    """Windows 客户端连 Linux/macOS 远端时，所有发往远端的路径必须保持 POSIX / 分隔符。"""
    ws = RemoteWorkspace(RemoteTarget(host="devbox", user="dev", path="~"))
    ws.hello = {"root": "/home/dev", "os": "linux", "platform": "Linux 6.8"}

    assert ws.remote_os == "linux"
    assert not ws.is_windows_remote
    assert ws.root_remote == "/home/dev"
    assert ws.format_remote_path(r"\home\dev") == "/home/dev"
    assert ws.format_remote_path(Path("/home/dev/proj")) == "/home/dev/proj"
    assert ws.format_remote_path(str(PureWindowsPath(r"\home\dev\proj"))) == "/home/dev/proj"

    policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=Path("/home/dev"),
        additional_writable_roots=(Path("/tmp/work"),),
    )
    payload = policy_to_json(policy, posix=True)
    assert payload["workspace_root"] == "/home/dev"
    assert payload["additional_writable_roots"] == ["/tmp/work"]


def test_remote_workspace_windows_paths_and_shell_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    """连 Windows 远端时使用反斜杠路径与 PowerShell 终端命令。"""
    monkeypatch.setattr("xsgent.remote.client.shutil.which", lambda _: "/usr/bin/ssh")
    ws = RemoteWorkspace(
        RemoteTarget(host="winbox", user="dev", path="~"),
        platform="windows",
    )
    ws.hello = {"root": r"C:\Users\dev", "os": "windows", "platform": "Windows 11"}

    assert ws.is_windows_remote
    assert ws.path_sep == "\\"
    assert ws.root_remote == r"C:\Users\dev"
    assert ws.format_remote_path("C:/Users/dev/app") == r"C:\Users\dev\app"
    argv = ws.shell_argv()
    assert "powershell" in argv[-1].lower()
    assert r"C:\Users\dev" in argv[-1]


def test_platform_preference_persisted_per_host() -> None:
    """按主机 origin 记住并读取远端平台选择。"""
    origin = "ssh://dev@winbox:2222"
    assert bundle.load_remote_platform(origin) is None
    bundle.save_remote_platform(origin, "windows")
    assert bundle.load_remote_platform(origin) == "windows"
    bundle.save_remote_platform(origin, "macos")
    assert bundle.load_remote_platform(origin) == "macos"


def test_deploy_auto_detects_macos_and_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX sh 探测自动识别 Darwin (macOS) 与 Linux，无需弹窗。"""
    fake_archive = tmp_path / "app-mac.tar.gz"
    fake_archive.write_bytes(b"tar")
    seen: list[tuple[tuple[int, int], str, str]] = []

    def fake_app_bundle(
        py_ver: tuple[int, int], machine: str, *, target_os: str = "linux"
    ) -> tuple[str, Path]:
        seen.append((py_ver, machine, target_os))
        return "app-mac123", fake_archive

    monkeypatch.setattr(bundle, "app_bundle", fake_app_bundle)

    def fake_ssh(script: str, stdin_file: Path | None, timeout: float) -> str:
        assert stdin_file is None
        return (
            "MACHINE=arm64\nSYSTEM=Darwin\nBASE=/Users/dev/.cache/xsgent-host\n"
            "PY=/opt/homebrew/bin/python3.12 3.12\nHAVE=app-mac123\n"
        )

    dep = bundle.deploy(fake_ssh, origin="ssh://dev@macbox", host_display="dev@macbox")
    assert dep.target_os == "macos"
    assert seen == [((3, 12), "arm64", "macos")]
    assert "PYTHONSAFEPATH=1" in dep.host_command("~")


def test_deploy_prompts_platform_when_posix_shell_fails_but_not_on_auth_error() -> None:
    """非 POSIX shell 探测失败抛 RemotePlatformRequiredError；SSH 认证失败不弹。"""

    def cmd_exe_ssh(script: str, stdin_file: Path | None, timeout: float) -> str:
        raise RemoteError(
            "ssh dev@winbox 失败（退出码 1）：'sh' is not recognized "
            "as an internal or external command"
        )

    with pytest.raises(RemotePlatformRequiredError) as exc_info:
        bundle.deploy(cmd_exe_ssh, origin="ssh://dev@winbox", host_display="dev@winbox")
    assert exc_info.value.origin == "ssh://dev@winbox"

    def auth_failed_ssh(script: str, stdin_file: Path | None, timeout: float) -> str:
        raise RemoteError(
            "ssh dev@winbox 失败（退出码 255）：Permission denied (publickey,password)."
        )

    with pytest.raises(RemoteError) as auth_exc:
        bundle.deploy(auth_failed_ssh, origin="ssh://dev@winbox", host_display="dev@winbox")
    assert not isinstance(auth_exc.value, RemotePlatformRequiredError)


def test_deploy_windows_remote_uses_powershell_and_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式选择 windows 平台时走 PowerShell 探测、zip 打包与 PowerShell 宿主启动命令。"""
    fake_zip = tmp_path / "app-win.zip"
    fake_zip.write_bytes(b"PK")
    seen_target_os: list[str] = []

    def fake_app_bundle(
        py_ver: tuple[int, int], machine: str, *, target_os: str = "linux"
    ) -> tuple[str, Path]:
        seen_target_os.append(target_os)
        return "app-win123", fake_zip

    monkeypatch.setattr(bundle, "app_bundle", fake_app_bundle)

    raw_calls: list[str] = []

    def fake_raw_ssh(command: str, stdin_file: Path | None, timeout: float) -> str:
        raw_calls.append(command)
        return (
            "MACHINE=AMD64\nSYSTEM=Windows\nBASE=C:\\Users\\dev\\AppData\\Local\\xsgent-host\n"
            "PY=C:\\Python312\\python.exe 3.12\nHAVE=app-win123\n"
        )

    def unused_sh(script: str, stdin_file: Path | None, timeout: float) -> str:
        raise AssertionError("Windows 部署不应调用 POSIX sh")

    dep = bundle.deploy(
        unused_sh,
        platform="windows",
        raw_ssh=fake_raw_ssh,
        origin="ssh://dev@winbox",
        host_display="dev@winbox",
    )
    assert dep.target_os == "windows"
    assert seen_target_os == ["windows"]
    assert len(raw_calls) == 1
    assert raw_calls[0].startswith("powershell ")
    host_cmd = dep.host_command("~")
    assert host_cmd.startswith("powershell ")
    assert "-EncodedCommand " in host_cmd


async def test_hub_browse_uses_posix_or_windows_parent_and_drives() -> None:
    """Hub._browse 按远端平台分别计算父目录与 sep/drives，不受本机 OS 影响。"""
    ws_linux = RemoteWorkspace(RemoteTarget(host="devbox", user="dev", path="~"))
    ws_linux.hello = {"root": "/home/dev", "os": "linux"}

    async def fake_linux_browse(path: str) -> tuple[str, list[str], list[str]]:
        assert path == "/home/dev"
        return "/home/dev", ["proj", ".cache"], []

    ws_linux.browse_detail = fake_linux_browse  # type: ignore[method-assign]
    res_linux = await Hub._browse(ws_linux, "/home/dev")
    assert res_linux == {
        "path": "/home/dev",
        "parent": "/home",
        "folders": ["proj"],
        "sep": "/",
    }

    ws_win = RemoteWorkspace(RemoteTarget(host="winbox", user="dev", path="~"), platform="windows")
    ws_win.hello = {"root": r"C:\Users\dev", "os": "windows"}

    async def fake_win_browse(path: str) -> tuple[str, list[str], list[str]]:
        return "C:\\", ["Users", "Projects"], ["C:\\", "D:\\"]

    ws_win.browse_detail = fake_win_browse  # type: ignore[method-assign]
    res_win = await Hub._browse(ws_win, "C:\\")
    assert res_win["sep"] == "\\"
    assert res_win["parent"] == ""
    assert res_win["drives"] == ["C:\\", "D:\\"]


async def test_handle_remote_connect_returns_choose_platform_on_non_posix() -> None:
    """handle_remote_connect 捕获 RemotePlatformRequiredError 时返回 choosePlatform 供前端弹窗。"""
    import asyncio
    from types import SimpleNamespace

    class FakeHub:
        remote_lock = asyncio.Lock()
        pending_remote = None

        def remote_conflict(self) -> None:
            return None

        async def start_workspace(self, ws: RemoteWorkspace, *, password: bool = False) -> None:
            raise RemotePlatformRequiredError(
                "请选择远端操作系统",
                host=ws.target.destination,
                origin=ws.target.origin,
            )

    req = RemoteConnectRequest(host="winbox", user="dev")
    res = await handle_remote_connect(FakeHub(), SimpleNamespace(send=lambda _: None), req)  # type: ignore[arg-type]
    assert res["choosePlatform"] is True
    assert res["host"] == "dev@winbox"
    assert res["origin"] == "ssh://dev@winbox"


def test_session_store_create_preserves_explicit_remote_cwd_text(tmp_path: Path) -> None:
    """远端会话传入 cwd_text 时按远端原生路径格式落盘。"""
    store = SessionStore(tmp_path)
    session = store.create(
        Path("/home/dev/repo"),
        remote="ssh://dev@devbox",
        cwd_text="/home/dev/repo",
    )
    assert session.cwd == "/home/dev/repo"
    reloaded = store.load(session.id)
    assert reloaded.cwd == "/home/dev/repo"


def test_dialogs_js_contains_platform_selector_and_vscode_prompt() -> None:
    """前端 dialogs.js 包含远端系统选择下拉与 chooseRemotePlatform 弹窗逻辑。"""
    dialogs = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "xsgent"
        / "web"
        / "static"
        / "js"
        / "dialogs.js"
    )
    text = dialogs.read_text(encoding="utf-8")
    assert "chooseRemotePlatform" in text
    assert "result.choosePlatform" in text
    assert 'name: "platform"' in text
