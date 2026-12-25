"""系统托盘图标（pystray）：常驻后台、单击打开界面、右键菜单操作。"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).parent / "assets"
ICON_PATH = ASSETS_DIR / "xsgent.ico"
TRAY_ICON_PATH = ASSETS_DIR / "tray.png"


class DesktopTray:
    """托盘图标与菜单。

    ``run()`` 阻塞运行托盘消息循环（浏览器模式放在主线程，窗口模式放在 ``webview.start``
    的 ``func`` 线程里）；``stop()`` 可在任意线程调用（包括菜单回调自己，用于退出）。
    """

    def __init__(
        self,
        *,
        title: str = "xSgent",
        on_open: Callable[[], None],
        on_copy_url: Callable[[], None],
        on_restart: Callable[[], None],
        on_open_data: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._title = title
        self._on_open = on_open
        self._on_copy_url = on_copy_url
        self._on_restart = on_restart
        self._on_open_data = on_open_data
        self._on_quit = on_quit
        self._icon: Any = None
        self._lock = threading.Lock()

    def _build(self) -> Any:
        with self._lock:
            if self._icon is not None:
                return self._icon
            import pystray  # pyright: ignore[reportMissingImports]
            from PIL import Image  # pyright: ignore[reportMissingImports]

            image = Image.open(TRAY_ICON_PATH)
            menu = pystray.Menu(
                pystray.MenuItem("打开 xSgent", self._menu(self._on_open), default=True),
                pystray.MenuItem("复制访问地址", self._menu(self._on_copy_url)),
                pystray.MenuItem("重启后台服务", self._menu(self._on_restart)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("打开数据目录", self._menu(self._on_open_data)),
                pystray.MenuItem("退出", self._menu(self._on_quit)),
            )
            self._icon = pystray.Icon("xsgent", image, self._title, menu)
            return self._icon

    @staticmethod
    def _menu(action: Callable[[], None]) -> Callable[[Any, Any], None]:
        def handler(icon: Any, item: Any) -> None:
            try:
                action()
            except Exception:
                _log.exception("托盘菜单动作失败")

        return handler

    def run(self) -> None:
        """阻塞运行托盘消息循环；托盘起不来时记日志后返回，由调用方收尾。"""
        try:
            self._build().run()
        except Exception:
            _log.exception("托盘循环异常退出")
            self._on_quit()

    def stop(self) -> None:
        with self._lock:
            icon = self._icon
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.stop()

    def notify(self, message: str, *, title: str | None = None) -> None:
        """弹系统托盘气泡提示（失败静默）。"""
        with self._lock:
            icon = self._icon
        if icon is None:
            return
        with contextlib.suppress(Exception):
            icon.notify(message, title or self._title)
