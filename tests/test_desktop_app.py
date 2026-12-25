"""桌面自举、标准流与界面生命周期，无需安装 Windows 图形依赖。"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, call

import pytest
from click.testing import CliRunner

from xsgent.desktop import app, instance, service, tray, window


def test_helper_with_real_pipes() -> None:
    program = """
import sys
from xsgent.desktop import app
assert 'xsgent.desktop.service' not in sys.modules
sys.stdin = sys.stdout = sys.stderr = None
app._ensure_streams(prefer_log=False)
print(sys.stdin.read())
print('诊断', file=sys.stderr)
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        input="输入",
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stdout == "输入\n"
    assert result.stderr == "诊断\n"


def test_regex_helper_restores_separate_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    streams = [io.StringIO("输入"), io.StringIO(), io.StringIO()]
    bind = Mock(side_effect=streams.__getitem__)
    monkeypatch.setattr(app, "_stream_from_fd", bind)
    for name in ("stdin", "stdout", "stderr"):
        monkeypatch.setattr(sys, name, None)

    def helper() -> int:
        print(sys.stdin.read())
        print("诊断", file=sys.stderr)
        return 7

    monkeypatch.setitem(
        sys.modules, "xsgent.agent.data_tool", SimpleNamespace(run_regex_helper=helper)
    )
    assert app.main(["--regex-helper"]) == 7
    app._ensure_streams(prefer_log=False)
    assert bind.call_args_list == [call(0), call(1), call(2)]
    assert streams[1].getvalue() == "输入\n"
    assert streams[2].getvalue() == "诊断\n"


def test_missing_stderr_never_uses_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", None)
    bind = Mock(return_value=None)
    monkeypatch.setattr(app, "_stream_from_fd", bind)
    app._ensure_streams(prefer_log=False)
    with sys.stderr as errors:
        print("错误", file=errors)
    bind.assert_called_once_with(2)
    assert not output.getvalue()


@pytest.mark.parametrize(("fd", "key"), [(0, -10), (1, -11), (2, -12)])
def test_missing_crt_fd_uses_duplicated_win32_handle(
    monkeypatch: pytest.MonkeyPatch, fd: int, key: int
) -> None:
    api = Mock(DUPLICATE_SAME_ACCESS=2)
    api.GetStdHandle.return_value = 101
    api.GetCurrentProcess.return_value = 9
    api.DuplicateHandle.return_value = 102
    crt = Mock()
    crt.open_osfhandle.return_value = 5
    wrap = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        patch.setitem(sys.modules, "_winapi", api)
        patch.setitem(sys.modules, "msvcrt", crt)
        patch.setattr(os, "O_BINARY", 0, raising=False)
        patch.setattr(os, "fstat", Mock(side_effect=OSError))
        patch.setattr(os, "fdopen", wrap)
        stream = app._stream_from_fd(fd)
    assert stream is wrap.return_value
    api.GetStdHandle.assert_called_once_with(key)
    api.DuplicateHandle.assert_called_once_with(9, 101, 9, 0, False, 2)
    crt.open_osfhandle.assert_called_once_with(102, os.O_RDONLY if fd == 0 else os.O_WRONLY)
    assert wrap.call_args.args == (5, "r" if fd == 0 else "w")
    assert wrap.call_args.kwargs["closefd"]


@pytest.fixture
def desktop(monkeypatch: pytest.MonkeyPatch) -> Mock:
    ui = Mock()
    ui.service.ensure_running.return_value = service.Endpoint(5080)
    ui.instance.wait_for_show.side_effect = lambda _: threading.Event().wait(0.01)
    monkeypatch.setattr(instance, "SingleInstance", Mock(return_value=ui.instance))
    monkeypatch.setattr(service, "DesktopService", Mock(return_value=ui.service))
    monkeypatch.setattr(service, "read_token", lambda: "test")
    monkeypatch.setattr(service, "webview_storage_dir", lambda: None)
    monkeypatch.setattr(tray, "DesktopTray", ui.tray_factory)
    monkeypatch.setattr(window, "DesktopWindow", Mock(return_value=ui.window))
    monkeypatch.setattr(app, "_setup_logging", Mock())
    monkeypatch.setattr(app, "_open_browser", ui.browser)
    monkeypatch.setattr(app, "_window_mode_available", lambda: True)
    return ui


@pytest.mark.parametrize("minimized", [False, True])
@pytest.mark.parametrize("created", [False, True])
def test_window_failure_runs_one_tray_and_cleans_up(
    desktop: Mock, minimized: bool, created: bool
) -> None:
    def fail_after_start(*, on_started: Callable[[], None]) -> None:
        desktop.instance.wait_for_show.assert_not_called()
        on_started()
        raise RuntimeError("窗口循环失败")

    if created:
        desktop.window.run.side_effect = fail_after_start
    else:
        desktop.window.create.side_effect = RuntimeError("窗口创建失败")
    assert app.main(["--window", "--minimized"] if minimized else ["--window"]) == 0
    desktop.tray_factory.return_value.run.assert_called_once_with()
    assert desktop.browser.call_count == (0 if minimized else 1)
    assert desktop.instance.drain_show.call_count == (0 if minimized else 1)
    desktop.service.stop.assert_called_once_with()
    desktop.instance.close.assert_called_once_with()


def test_tray_constructor_failure_cleans_up(desktop: Mock) -> None:
    desktop.tray_factory.side_effect = RuntimeError("托盘不可用")
    with pytest.raises(RuntimeError, match="托盘不可用"):
        app.main([])
    desktop.service.stop.assert_called_once_with()
    desktop.instance.close.assert_called_once_with()


def test_restart_is_async_and_coalesces_clicks(desktop: Mock) -> None:
    started = threading.Event()
    release = threading.Event()
    notified = threading.Event()
    icon = desktop.tray_factory.return_value

    def restart() -> service.Endpoint:
        started.set()
        assert release.wait(2)
        return service.Endpoint(5090)

    def click() -> None:
        action = desktop.tray_factory.call_args.kwargs["on_restart"]
        action()
        assert started.wait(2)
        action()
        release.set()
        assert notified.wait(2)

    desktop.service.restart.side_effect = restart
    desktop.window.run.side_effect = lambda on_started: on_started()
    icon.run.side_effect = click
    icon.notify.side_effect = lambda _: notified.set()
    assert app.main(["--window"]) == 0
    desktop.service.restart.assert_called_once_with()
    desktop.window.load_url.assert_called_once_with(service.Endpoint(5090).login_url("test"))


def test_winforms_dispatch_and_quit_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    widget = Mock(uid="id")
    browser = Mock(InvokeRequired=True)
    browser.Invoke.side_effect = lambda action: action()
    forms = Mock()
    view = window.DesktopWindow("about:blank")
    view._window = widget
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda callback: callback))
    monkeypatch.setitem(sys.modules, "System.Windows.Forms", forms)
    monkeypatch.setitem(
        sys.modules,
        "webview.platforms.winforms",
        SimpleNamespace(BrowserView=SimpleNamespace(instances={"id": browser})),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    view.show()
    view.hide()
    view.load_url("new")
    browser.Invoke.side_effect = RuntimeError("Invoke 失败")
    view.quit()
    assert browser.Invoke.call_count == 4
    assert widget.method_calls == [call.show(), call.restore(), call.hide(), call.load_url("new")]
    forms.Application.Exit.assert_called_once_with()


def _load_windows_launcher():
    path = Path(__file__).resolve().parents[1] / "packaging" / "windows" / "launcher.py"
    spec = importlib.util.spec_from_file_location("xsgent_windows_launcher", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("executable", "argv", "expected"),
    [
        (r"C:\xSgent\xsgent-cli.exe", ["--sandbox-helper", "--mode", "read-only"], "desktop"),
        (r"C:\xSgent\xsgent-cli.exe", ["--regex-helper"], "desktop"),
        (r"C:\xSgent\xsgent-cli.exe", ["run", "hi"], "cli"),
        (r"C:\xSgent\xSgent.exe", ["--minimized"], "desktop"),
    ],
)
def test_windows_launcher_dispatch_prioritizes_helpers(
    monkeypatch: pytest.MonkeyPatch,
    executable: str,
    argv: list[str],
    expected: str,
) -> None:
    """冻结态 xsgent-cli.exe 自调用内部 helper 时必须走 desktop.app.main，而非 Click CLI。"""
    launcher = _load_windows_launcher()
    desktop_main = Mock(return_value=11)
    cli_main = Mock(return_value=22)
    monkeypatch.setitem(sys.modules, "xsgent.desktop.app", SimpleNamespace(main=desktop_main))
    monkeypatch.setitem(sys.modules, "xsgent.cli", SimpleNamespace(main=cli_main))
    code = launcher.dispatch(argv=argv, executable=executable)
    if expected == "desktop":
        assert code == 11
        desktop_main.assert_called_once_with(argv)
        cli_main.assert_not_called()
    else:
        assert code == 22
        cli_main.assert_called_once_with(args=argv)
        desktop_main.assert_not_called()


def test_cli_tui_reports_friendly_error_when_textual_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 安装包排除 textual 时，xsgent-cli.exe tui 应给出明确提示而非裸回溯。"""
    import builtins

    from xsgent.cli import main as cli_main

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "xsgent.tui.app":
            raise ModuleNotFoundError("No module named 'textual'", name="textual")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    result = CliRunner().invoke(cli_main, ["tui"])
    assert result.exit_code != 0
    assert "未内置全屏 TUI" in result.output
    assert "textual" in result.output
