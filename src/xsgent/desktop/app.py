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
from pathlib import Path
from typing import Any

from xsgent import __version__
from xsgent.desktop.instance import SingleInstance
from xsgent.desktop.service import (
    DesktopService,
    DesktopStartupError,
    Endpoint,
    read_token,
    webview_storage_dir,
)
from xsgent.paths import xsgent_home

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
    """把继承下来的标准输出句柄包成文本流；句柄无效返回 None。"""
    try:
        os.fstat(fd)
        return os.fdopen(fd, "w", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return None


def _ensure_streams(*, prefer_log: bool) -> None:
    """窗口化 exe 里 ``sys.stdout`` / ``sys.stderr`` 可能是 None 或按 OEM 代码页包装。

    - ``--serve``（prefer_log=True）：优先把输出按 UTF-8 接到 ``XSGENT_DESKTOP_LOG`` 日志；
      即使 Python 层已有 std 流也替换掉，保证日志与错误弹窗不会因 cp936/UTF-8 混写而乱码。
    - ``--sandbox-helper``：优先接回被继承的 fd 1/2（调用方用管道读取错误前缀），并把
      已有流统一改成 UTF-8。
    """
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
        for old in (sys.stdout, sys.stderr):
            if old is not None:
                with contextlib.suppress(Exception):
                    old.flush()
        sys.stdout = log_stream
        sys.stderr = log_stream
        return
    if sys.stdout is None or sys.stderr is None:
        stream = _stream_from_fd(1) or _stream_from_fd(2)
        if stream is None:
            # 进程级输出流，不关闭
            stream = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    # 已有的流可能按系统代码页（中文 Windows 为 cp936）编码，统一改成 UTF-8
    for current in (sys.stdout, sys.stderr):
        reconfigure = getattr(current, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


def _run_serve(args: argparse.Namespace) -> int:
    """服务子进程模式：直接在本进程里跑 ``xsgent web``（不经过 click，也不自动开浏览器）。"""
    _ensure_streams(prefer_log=True)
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
    hosts = tuple(args.host) if args.host else ("127.0.0.1",)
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
        handler = logging.FileHandler(log_path, encoding="utf-8")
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

            ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)  # type: ignore[attr-defined]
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

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalFree.restype = ctypes.c_void_p
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    user32.OpenClipboard.argtypes = (ctypes.c_void_p,)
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

    instance = SingleInstance()
    if not instance.acquire():
        # 已有实例在跑：通知它把界面重新打开，自己立刻退出
        if instance.signal_show():
            _log.info("已有实例在运行，已通知它打开界面")
            return 0
        _message_box(
            "xSgent",
            "xSgent 已在后台运行，但没能唤起它的界面。\n请从系统托盘图标打开，或稍后重试。",
        )
        instance.close()
        return 0

    cwd = (args.cwd or Path.home()).expanduser()
    if not cwd.is_dir():
        cwd = Path.home()
    service = DesktopService(cwd=cwd, preferred_port=args.port or None)
    try:
        endpoint = service.ensure_running()
    except DesktopStartupError as exc:
        _message_box("xSgent 启动失败", str(exc))
        instance.close()
        return 1
    except Exception as exc:  # 兜底：别静默退出
        _log.exception("未知启动错误")
        _message_box("xSgent 启动失败", f"{type(exc).__name__}: {exc}\n\n日志：{log_path}")
        instance.close()
        return 1
    _log.info("后台服务就绪：%s", endpoint.url)

    from xsgent.desktop.tray import DesktopTray

    holder: dict[str, Any] = {"endpoint": endpoint, "window": None, "tray": None}
    notified = {"hidden": False}

    def login_url() -> str:
        """现读令牌：服务端可能刚生成，或用户刚删掉 web-token 并重启。"""
        return holder["endpoint"].login_url(read_token())

    def open_ui() -> None:
        """打开界面：窗口模式唤起应用窗口，浏览器模式用系统默认浏览器打开地址。"""
        window = holder["window"]
        if window is not None:
            window.show()
            return
        url = login_url()
        if not _open_browser(url):
            _message_box("xSgent", f"没能自动打开浏览器，请手动访问：\n{url}")

    def copy_url() -> None:
        tray = holder["tray"]
        url = login_url()
        if _copy_to_clipboard(url):
            if tray is not None:
                tray.notify("访问地址已复制到剪贴板")
        elif tray is not None:
            tray.notify(f"复制失败，请手动复制：{url}")

    def on_open_data() -> None:
        _open_in_file_manager(xsgent_home())

    def on_restart() -> None:
        window = holder["window"]
        tray = holder["tray"]
        try:
            new_endpoint: Endpoint = service.restart()
        except DesktopStartupError as exc:
            _log.error("重启后台服务失败：%s", exc)
            if tray is not None:
                tray.notify(f"重启失败：{exc}")
            return
        holder["endpoint"] = new_endpoint
        _log.info("后台服务已重启：%s", new_endpoint.url)
        if window is not None:
            window.load_url(login_url())
        elif tray is not None:
            tray.notify(f"后台服务已重启：{new_endpoint.url}")

    def on_hidden() -> None:
        tray = holder["tray"]
        if tray is not None and not notified["hidden"]:
            notified["hidden"] = True
            tray.notify("仍在后台运行，点击托盘图标可重新打开窗口。")

    def on_quit() -> None:
        """托盘菜单“退出”：停托盘循环并（窗口模式下）销毁窗口，收尾交给主线程。"""
        window = holder["window"]
        tray = holder["tray"]
        if window is not None:
            window.quit()
        if tray is not None:
            tray.stop()

    tray = DesktopTray(
        title="xSgent",
        on_open=open_ui,
        on_copy_url=copy_url,
        on_restart=on_restart,
        on_open_data=on_open_data,
        on_quit=on_quit,
    )
    holder["tray"] = tray

    use_window = bool(args.window)
    window: Any = None
    if use_window and not _window_mode_available():
        _log.warning("未安装 pywebview，--window 不可用，改用系统浏览器")
        use_window = False
    if use_window:
        from xsgent.desktop.window import DesktopWindow

        window = DesktopWindow(
            login_url(),
            title=f"xSgent {__version__}",
            storage_path=webview_storage_dir(),
            hidden=args.minimized,
            debug=args.debug,
            on_hidden=on_hidden,
        )
        holder["window"] = window
        window.create()

    stop_watch = threading.Event()

    def watch_instance() -> None:
        """再次双击图标时，新实例发出显示信号，这里把界面叫出来。"""
        while not stop_watch.is_set():
            if instance.wait_for_show(300):
                _log.info("收到唤起界面信号")
                open_ui()

    watcher = threading.Thread(target=watch_instance, name="xsgent-show-watcher", daemon=True)
    watcher.start()

    try:
        if use_window:
            try:
                window.run(on_started=tray.run)
            except Exception as exc:
                # 原生窗口起不来（缺 WebView2 运行时等）：退回系统浏览器 + 托盘
                _log.exception("原生窗口启动失败，退回系统浏览器")
                holder["window"] = None
                _message_box(
                    "xSgent",
                    f"原生窗口启动失败，已改用系统浏览器打开界面。\n\n{type(exc).__name__}: {exc}",
                )
                _open_browser(login_url())
                tray.run()
        else:
            if not args.minimized:
                open_ui()
            tray.run()
    finally:
        stop_watch.set()
        watcher.join(timeout=1.5)
        with contextlib.suppress(Exception):
            tray.stop()
        instance.close()
        service.stop()
        _log.info("桌面端退出")
    return 0


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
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
