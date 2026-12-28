"""桌面端入口：后台常驻本地 Web 服务 + 托盘常驻，点击打开界面。

两种界面形态：
- 默认（浏览器模式）：用系统默认浏览器打开 ``http://127.0.0.1:<端口>/?token=...``；
- ``--window``（应用窗口模式，实验）：用 WebView2 原生窗口承载同一页面，起不来时自动退回浏览器。

生命周期：
- 首次启动：在后台挂起本地 Web 服务（独立子进程），托盘出现并打开界面；
- 再次启动：不重复起服务，直接唤起界面（Windows 命名事件）；
- 托盘菜单“退出”才停止服务；``--minimized`` 只挂服务和托盘、不弹界面（开机自启用）；
- ``--serve``：服务子进程模式（同一个 exe 自调用）。
- ``--sandbox-helper``：冻结后充当 Windows 沙箱 helper（替代 ``python -m``）。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from xsgent import __version__
from xsgent.paths import xsgent_home
from xsgent.winconsole import ensure_hidden_console

if TYPE_CHECKING:
    from xsgent.desktop.instance import SingleInstance
    from xsgent.desktop.service import DesktopService, Endpoint
    from xsgent.desktop.window import DesktopWindow

_log = logging.getLogger("xsgent.desktop")


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="xsgent-desktop",
        description="xSgent 桌面端：后台挂起本地 Web 服务，托盘常驻，点击打开界面。",
    )
    parser.add_argument(
        "--window",
        action="store_true",
        help="用原生应用窗口（WebView2）显示界面，默认用系统浏览器打开。",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="只在后台挂起服务和托盘图标，不打开界面（开机自启使用）。",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="首选端口；不指定时沿用上次端口，其次 5080，都被占用则自动选空闲端口。",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="网页默认工作目录；默认用户主目录。",
    )
    parser.add_argument(
        "--debug", action="store_true", help="应用窗口模式下打开 WebView 开发者工具。"
    )
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--host", action="append", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def _stream_from_fd(fd: int) -> Any:
    """窗口化 exe 的 CRT 可能没有标准 fd，但 Win32 仍保留父进程传入的管道。"""
    mode = "r" if fd == 0 else "w"
    try:
        os.fstat(fd)
    except OSError:
        if sys.platform != "win32":
            return None
        try:
            import _winapi
            import msvcrt

            handle = _winapi.GetStdHandle((-10, -11, -12)[fd])
            if not handle or handle == -1:
                return None
            # open_osfhandle 接管所有权，只交给它副本，保留原句柄供沙箱继承。
            process = _winapi.GetCurrentProcess()
            duplicate = _winapi.DuplicateHandle(
                process, handle, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS
            )
            try:
                flags = os.O_RDONLY if fd == 0 else os.O_WRONLY
                fd = msvcrt.open_osfhandle(duplicate, flags | os.O_BINARY)
            except Exception:
                _winapi.CloseHandle(duplicate)
                raise
        except (OSError, ValueError):
            return None
        owned = True
    else:
        owned = False
    return os.fdopen(fd, mode, encoding="utf-8", errors="replace", buffering=1, closefd=owned)


def _ensure_streams(*, prefer_log: bool) -> None:
    """窗口化 exe 里 ``sys.stdout`` / ``sys.stderr`` 可能是 None 或按 OEM 代码页包装。

    - ``--serve``（prefer_log=True）：优先把输出按 UTF-8 接到 ``XSGENT_DESKTOP_LOG`` 日志；
      即使 Python 层已有 std 流也替换掉，保证日志与错误弹窗不会因 cp936/UTF-8 混写而乱码。
    - ``--sandbox-helper``：优先接回被继承的 fd 1/2（调用方用管道读取错误前缀），并把
      已有流统一改成 UTF-8。
    """
    if sys.stdin is None:
        sys.stdin = _stream_from_fd(0) or open(os.devnull, encoding="utf-8")  # noqa: SIM115
    log_stream: Any = None
    if prefer_log:
        log_path = os.environ.get("XSGENT_DESKTOP_LOG", "").strip()
        if log_path:
            with contextlib.suppress(OSError):
                Path(log_path).parent.mkdir(parents=True, exist_ok=True)
                # 这个流会赋给 sys.stdout/sys.stderr 并活到进程结束，不需要 with 关闭
                log_stream = open(  # noqa: SIM115
                    log_path, "a", encoding="utf-8", errors="replace", buffering=1
                )
    if log_stream is not None:
        for old in (sys.stdout, sys.stderr if sys.stderr is not sys.stdout else None):
            if old is not None:
                with contextlib.suppress(Exception):
                    old.flush()
        sys.stdout = log_stream
        sys.stderr = log_stream
        return
    if sys.stdout is None:
        sys.stdout = _stream_from_fd(1) or open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = _stream_from_fd(2) or open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    # 已有的流可能按系统代码页（中文 Windows 为 cp936）编码，统一改成 UTF-8
    for current in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(current, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


def _run_serve(args: argparse.Namespace) -> int:
    """服务子进程模式：直接在本进程里跑 ``xsgent web``（不经过 click，也不自动开浏览器）。"""
    _ensure_streams(prefer_log=True)
    # 冻结态是 GUI 子系统进程，没有控制台：分配隐藏控制台，让 git / rg / 命令等子进程继承，
    # 否则每个控制台子进程都会在桌面上弹出一个黑框。
    ensure_hidden_console()
    from xsgent.agent.session import set_writer_kind
    from xsgent.config import ConfigError, load_settings
    from xsgent.web.server import serve

    set_writer_kind("web")
    try:
        # 桌面端首次启动允许尚未配置 API key：先起界面，让用户在 Web 设置里添加模型来源
        settings = load_settings(require_model=False)
    except ConfigError as exc:
        print(f"xSgent 配置加载失败：{exc}", file=sys.stderr, flush=True)
        return 1
    if not settings.api_key.get_secret_value() and not any(
        provider.enabled for provider in settings.providers
    ):
        print(
            "提示：尚未配置 API key 或模型来源，已启动界面；请在网页“设置”中添加模型来源。",
            file=sys.stderr,
            flush=True,
        )
    from xsgent.web.network import load_web_network_config

    hosts = (
        tuple(args.host)
        if args.host
        else load_web_network_config().effective_bind_hosts(ensure_loopback=True)
    )
    cwd = (args.cwd or Path.home()).expanduser()
    if not cwd.is_dir():
        cwd = Path.home()
    serve(settings, cwd, hosts=hosts, port=args.port, open_browser=False)
    return 0


def _setup_logging() -> Path:
    """桌面壳日志写到 ``~/.xsgent/desktop/desktop.log``。"""
    log_path = xsgent_home() / "desktop" / "desktop.log"
    with contextlib.suppress(OSError):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger()
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        root.addHandler(handler)
    return log_path


def _message_box(title: str, text: str) -> None:
    """启动失败时弹原生提示框（窗口化 exe 没有控制台可看）。"""
    _log.error("%s：%s", title, text.replace("\n", " | "))
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            import ctypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
            user32.MessageBoxW.argtypes = (
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
            )
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, text, title, 0x10)
            return
    print(f"{title}\n{text}", file=sys.stderr)


def _open_in_file_manager(path: Path) -> None:
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            os.startfile(str(path))  # type: ignore[attr-defined]
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.Popen([opener, str(path)])


def _open_browser(url: str) -> bool:
    """用系统默认浏览器打开界面；失败返回 False。"""
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        _log.exception("打开系统浏览器失败")
        return False


def _copy_clipboard_windows(text: str) -> bool:
    """纯 ctypes 写剪贴板（CF_UNICODETEXT），不依赖 pywin32。"""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    user32 = ctypes.WinDLL("user32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.restype = ctypes.c_void_p
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    user32.OpenClipboard.argtypes = (ctypes.c_void_p,)
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = ()
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.CloseClipboard.argtypes = ()
    user32.CloseClipboard.restype = ctypes.c_int
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)

    data = text.encode("utf-16-le") + b"\x00\x00"
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False
    handle: int | None = None
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return False
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            return False
        handle = None  # 内存所有权已交给系统
        return True
    finally:
        user32.CloseClipboard()
        if handle:
            kernel32.GlobalFree(handle)


def _copy_to_clipboard(text: str) -> bool:
    if sys.platform == "win32":
        try:
            return _copy_clipboard_windows(text)
        except Exception:
            _log.exception("写剪贴板失败")
            return False
    for command in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(command, input=text.encode("utf-8"), check=True, timeout=3)
            return True
    return False


def _window_mode_available() -> bool:
    """应用窗口模式需要 pywebview（可选依赖）；没装就退回浏览器模式。"""
    return importlib.util.find_spec("webview") is not None


def _run_gui(args: argparse.Namespace) -> int:
    log_path = _setup_logging()
    _log.info(
        "桌面端启动 version=%s pid=%s frozen=%s mode=%s",
        __version__,
        os.getpid(),
        _is_frozen(),
        "window" if args.window else "browser",
    )

    from xsgent.desktop.instance import SingleInstance
    from xsgent.desktop.service import DesktopService, DesktopStartupError

    with contextlib.ExitStack() as cleanup:
        instance = SingleInstance()
        cleanup.callback(instance.close)
        if not instance.acquire():
            if not instance.signal_show():
                _message_box("xSgent", "xSgent 已在后台运行，请从系统托盘图标打开，或稍后重试。")
            return 0
        cwd = (args.cwd or Path.home()).expanduser()
        service = DesktopService(
            cwd=cwd if cwd.is_dir() else Path.home(), preferred_port=args.port or None
        )
        try:
            endpoint = service.ensure_running()
        except DesktopStartupError as exc:
            _message_box("xSgent 启动失败", str(exc))
            return 1
        except Exception as exc:
            _log.exception("未知启动错误")
            _message_box("xSgent 启动失败", f"{type(exc).__name__}: {exc}\n\n日志：{log_path}")
            return 1
        cleanup.callback(service.stop)
        return _run_ui(args, instance, service, endpoint)


def _run_ui(
    args: argparse.Namespace, instance: SingleInstance, service: DesktopService, endpoint: Endpoint
) -> int:
    from xsgent.desktop.service import read_token, webview_storage_dir
    from xsgent.desktop.tray import DesktopTray

    lock = threading.Lock()
    window: DesktopWindow | None = None
    notified = False
    restarting = False
    closing = threading.Event()
    restart_worker: threading.Thread | None = None
    tray_started = threading.Event()
    tray_done = threading.Event()

    def login_url() -> str:
        """现读令牌：服务端可能刚生成，或用户刚删掉 web-token 并重启。"""
        with lock:
            return endpoint.login_url(read_token())

    def open_ui() -> None:
        """打开界面：窗口模式唤起应用窗口，浏览器模式用系统默认浏览器打开地址。"""
        with lock:
            current = window
            if restarting or closing.is_set():
                return
            url = endpoint.login_url(read_token()) if current is None else None
        if current is not None:
            current.show()
        elif url and not _open_browser(url):
            _message_box("xSgent", f"没能自动打开浏览器，请手动访问：\n{url}")

    def copy_url() -> None:
        with lock:
            if restarting or closing.is_set():
                return
            url = endpoint.login_url(read_token())
        if _copy_to_clipboard(url):
            tray.notify("访问地址已复制到剪贴板")
        else:
            tray.notify(f"复制失败，请手动复制：{url}")

    def on_open_data() -> None:
        _open_in_file_manager(xsgent_home())

    def restart() -> None:
        nonlocal endpoint, restarting
        try:
            updated = service.restart()
            with lock:
                endpoint = updated
                current = window
            if closing.is_set():
                return
            if current is not None:
                current.load_url(login_url())
            tray.notify(f"后台服务已重启：{updated.url}")
        except Exception as exc:
            _log.exception("重启后台服务失败")
            if not closing.is_set():
                tray.notify(f"重启失败：{exc}")
        finally:
            with lock:
                restarting = False

    def on_restart() -> None:
        nonlocal restarting, restart_worker
        with lock:
            if restarting or closing.is_set():
                return
            worker = threading.Thread(target=restart, name="xsgent-restart", daemon=True)
            worker.start()
            restarting = True
            restart_worker = worker

    def on_hidden() -> None:
        nonlocal notified
        with lock:
            if notified:
                return
            notified = True
        tray.notify("仍在后台运行，点击托盘图标可重新打开窗口。")

    def on_quit() -> None:
        """托盘菜单“退出”：停托盘循环并（窗口模式下）销毁窗口，收尾交给主线程。"""
        closing.set()
        with lock:
            current = window
        try:
            if current is not None:
                current.quit()
        finally:
            tray.stop()

    tray = DesktopTray(
        title="xSgent",
        on_open=open_ui,
        on_copy_url=copy_url,
        on_restart=on_restart,
        on_open_data=on_open_data,
        on_quit=on_quit,
    )

    def watch_instance() -> None:
        """再次双击图标时，新实例发出显示信号，这里把界面叫出来。"""
        while not closing.is_set():
            if instance.wait_for_show(300):
                _log.info("收到唤起界面信号")
                open_ui()

    watcher = threading.Thread(target=watch_instance, name="xsgent-show-watcher", daemon=True)

    def run_tray() -> None:
        with lock:
            if closing.is_set() or tray_started.is_set():
                return
            tray_started.set()
        try:
            if not args.minimized:
                instance.drain_show()
            watcher.start()
            tray.run()
        except Exception:
            on_quit()
            raise
        finally:
            tray_done.set()

    try:
        if args.window and _window_mode_available():
            try:
                from xsgent.desktop.window import DesktopWindow

                window = DesktopWindow(
                    login_url(),
                    title=f"xSgent {__version__}",
                    storage_path=webview_storage_dir(),
                    hidden=args.minimized,
                    debug=args.debug,
                    on_hidden=on_hidden,
                )
                window.create()
                window.run(on_started=run_tray)
                return 0
            except Exception:
                _log.exception("原生窗口启动失败，退回系统浏览器")
                with lock:
                    window = None
        if not args.minimized and not closing.is_set():
            open_ui()
        if not tray_started.is_set():
            run_tray()
        tray_done.wait()
    finally:
        closing.set()
        with lock:
            worker = restart_worker
        if worker is not None:
            worker.join()
        if watcher.is_alive():
            watcher.join(timeout=1.5)
        with contextlib.suppress(Exception):
            tray.stop()
    return 0


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw == ["--regex-helper"]:
        _ensure_streams(prefer_log=False)
        from xsgent.agent.data_tool import run_regex_helper

        return run_regex_helper()
    if raw == ["--ssh-askpass"]:
        _ensure_streams(prefer_log=False)
        from xsgent.remote.client import run_ssh_askpass

        return run_ssh_askpass()
    if raw and raw[0] == "--sandbox-helper":
        # 冻结后的桌面 exe 充当 Windows 沙箱 helper：参数原样转交
        _ensure_streams(prefer_log=False)
        from xsgent.agent.sandbox_windows_exec import main as helper_main

        return helper_main(raw[1:])
    args = _parse(raw)
    if args.serve:
        return _run_serve(args)
    return _run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
