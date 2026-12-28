"""原生窗口：用 WebView2（pywebview 的 edgechromium 后端）承载 xsgent web 界面。

关窗口不退出：默认隐藏到托盘，只有 ``quit()`` 才真正销毁窗口、结束 pywebview 主循环。
"""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from xsgent.desktop.tray import ICON_PATH

_log = logging.getLogger(__name__)

_APP_USER_MODEL_ID = "xsgent.desktop"
_BG_COLOR = "#121314"


class DesktopWindow:
    """主窗口封装。pywebview 的窗口对象在 ``create()`` 之后才存在。"""

    def __init__(
        self,
        url: str,
        *,
        title: str = "xSgent",
        storage_path: Path | None = None,
        hidden: bool = False,
        debug: bool = False,
        on_hidden: Callable[[], None] | None = None,
    ) -> None:
        self._url = url
        self._title = title
        self._storage_path = storage_path
        self._hidden = hidden
        self._debug = debug
        self._on_hidden = on_hidden
        self._window: Any = None
        self._quitting = False

    @property
    def widget(self) -> Any:
        return self._window

    def create(self) -> Any:
        """创建窗口对象（必须在主线程、``run()`` 之前调用）。"""
        import webview  # pyright: ignore[reportMissingImports]

        if self._storage_path is not None:
            with contextlib.suppress(OSError):
                self._storage_path.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            with contextlib.suppress(Exception):
                import ctypes

                shell32 = ctypes.WinDLL("shell32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
                shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = (ctypes.c_wchar_p,)
                shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
                shell32.SetCurrentProcessExplicitAppUserModelID(_APP_USER_MODEL_ID)
        self._window = webview.create_window(
            self._title,
            self._url,
            width=1280,
            height=840,
            min_size=(900, 560),
            hidden=self._hidden,
            background_color=_BG_COLOR,
            text_select=True,
            zoomable=True,
            confirm_close=False,
        )
        self._window.events.closing += self._on_closing
        self._window.events.shown += self._apply_icon
        return self._window

    def run(self, *, on_started: Callable[[], None] | None = None) -> None:
        """进入 GUI 主循环（阻塞到窗口被销毁）。

        ``on_started`` 在独立线程里运行，托盘消息循环放在那里。
        """
        import webview  # pyright: ignore[reportMissingImports]

        webview.start(
            func=on_started,
            gui="edgechromium" if sys.platform == "win32" else None,
            debug=self._debug,
            private_mode=False,
            storage_path=str(self._storage_path) if self._storage_path is not None else None,
            icon=str(ICON_PATH) if ICON_PATH.exists() else None,
        )

    def _on_closing(self) -> bool:
        """用户点 X：隐藏窗口并通知外层，返回 False 取消这次关闭。"""
        if self._quitting:
            return True
        self.hide()
        if self._on_hidden is not None:
            with contextlib.suppress(Exception):
                self._on_hidden()
        return False

    def _apply_icon(self) -> None:
        """把任务栏/标题栏图标换成 xsgent 图标（pywebview 在 Windows 上不处理 icon 参数）。"""
        if sys.platform != "win32" or self._window is None or not ICON_PATH.exists():
            return
        try:
            from System import Action  # pyright: ignore[reportMissingImports]
            from System.Drawing import Icon  # pyright: ignore[reportMissingImports]
            from webview.platforms.winforms import BrowserView  # pyright: ignore[reportMissingImports]

            browser = BrowserView.instances.get(self._window.uid)
            if browser is None:
                return

            def apply() -> None:
                browser.Icon = Icon(str(ICON_PATH))

            if browser.InvokeRequired:
                browser.Invoke(Action(apply))
            else:
                apply()
        except Exception:
            _log.debug("设置窗口图标失败", exc_info=True)

    def _dispatch_ui(self, callback: Callable[[], None]) -> bool:
        """托盘和监听线程通过 WinForms 消息循环操作窗口。"""
        if self._window is None:
            return True
        try:
            if sys.platform == "win32":
                from System import Action  # pyright: ignore[reportMissingImports]
                from webview.platforms.winforms import BrowserView  # pyright: ignore[reportMissingImports]

                browser = BrowserView.instances[self._window.uid]
                if browser.InvokeRequired:
                    browser.Invoke(Action(callback))
                    return True
            callback()
            return True
        except Exception:
            _log.exception("窗口操作失败")
            return False

    def show(self) -> None:
        def restore() -> None:
            self._window.show()
            self._window.restore()

        self._dispatch_ui(restore)

    def hide(self) -> None:
        self._dispatch_ui(lambda: self._window.hide())

    def load_url(self, url: str) -> None:
        self._url = url
        self._dispatch_ui(lambda: self._window.load_url(url))

    def quit(self) -> None:
        """销毁失败时请求所有 WinForms 消息循环退出。"""
        self._quitting = True
        if not self._dispatch_ui(lambda: self._window.destroy()) and sys.platform == "win32":
            try:
                from System.Windows.Forms import Application  # pyright: ignore[reportMissingImports]

                Application.Exit()
            except Exception:
                _log.exception("请求 WinForms 退出失败")
