"""/remote 的弹窗：填写主机与账号连接远端；连上后浏览目录选择工作区。"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import ClassVar

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from xsgent.logs import get_logger
from xsgent.remote.client import PASSWORD_ENV, RemoteWorkspace
from xsgent.remote.protocol import RemoteError
from xsgent.remote.target import RemoteTarget

_log = get_logger(__name__)
_USE_FOLDER = "use"


def close_in_background(workspace: RemoteWorkspace) -> None:
    """断开连接最多要等十几秒：放到后台线程，不卡界面。"""
    threading.Thread(target=workspace.close, name="xsgent-remote-close", daemon=True).start()


class RemoteConnectScreen(ModalScreen[RemoteWorkspace | None]):
    """连接表单：主机与账号必填，密码、端口、工作区可留空。成功时返回已连接的工作区。

    reconnect：重新打开已有的远端会话。打开后立即按 target 连接，机器与目录不可改，
    只有密钥被拒时才需要在这里补密码。

    密码只交给 RemoteWorkspace（内存 + ssh 子进程环境变量），不写日志、历史或配置。
    """

    DEFAULT_CSS = """
    RemoteConnectScreen { align: center middle; }
    RemoteConnectScreen > Vertical { width: 66; max-width: 94%; height: auto;
        border: round $primary; background: $surface; padding: 1 2; }
    RemoteConnectScreen Horizontal { height: auto; }
    RemoteConnectScreen .label { width: 10; height: 1; }
    RemoteConnectScreen Input { width: 1fr; height: 1; border: none; padding: 0 1;
        margin-bottom: 1; }
    RemoteConnectScreen Input:focus { border: none; background: $primary 20%; }
    RemoteConnectScreen #remote-status { height: auto; max-height: 8; margin-bottom: 1; }
    RemoteConnectScreen #remote-buttons { height: 3; align: right middle; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "取消")]

    def __init__(self, target: RemoteTarget | None = None, *, reconnect: bool = False) -> None:
        super().__init__()
        self.target = target
        self.reconnect = reconnect and target is not None
        self.connecting = False

    def compose(self) -> ComposeResult:
        target = self.target
        port = str(target.port) if target is not None and target.port else ""
        path = target.path if target is not None and target.path != "~" else ""
        rows = (
            ("主机 / IP", "remote-host", target.host if target else "", "10.0.0.5", False),
            ("账号", "remote-user", (target.user or "") if target else "", "登录用户名", False),
            ("密码", "remote-password", "", "可选；留空则用 SSH 密钥", True),
            ("端口", "remote-port", port, "可选；默认 22 或 ~/.ssh/config", False),
            ("工作区", "remote-path", path, "可选；留空则连上后再选", False),
        )
        with Vertical() as card:
            card.border_title = "重新连接远程工作区" if self.reconnect else "连接远程工作区"
            for label, field_id, value, placeholder, secret in rows:
                with Horizontal():
                    yield Static(label, classes="label")
                    yield Input(
                        value,
                        placeholder=placeholder,
                        password=secret,
                        id=field_id,
                        disabled=self.reconnect and not secret,
                    )
            yield Static("", id="remote-status", markup=False)
            with Horizontal(id="remote-buttons"):
                yield Button("取消", id="cancel")
                yield Button("连接", variant="primary", id="connect")

    def on_mount(self) -> None:
        # 主机、账号已经带入时直接停在密码框，回车即可连接
        filled = self.reconnect or (self.target is not None and self.target.user)
        self.query_one("#remote-password" if filled else "#remote-host", Input).focus()
        if self.reconnect:
            self._start()

    def _value(self, field_id: str) -> str:
        return self.query_one(f"#{field_id}", Input).value.strip()

    def _show(self, text: str, *, error: bool = False) -> None:
        if self.is_attached:
            style = "#f85149" if error else "dim"
            self.query_one("#remote-status", Static).update(Text(text, style=style))

    def _build_target(self) -> RemoteTarget:
        if self.reconnect and self.target is not None:
            return self.target  # 原样使用：账号可能由 ~/.ssh/config 决定而留空
        host, user, port = (self._value(f"remote-{name}") for name in ("host", "user", "port"))
        if "@" in host and not user:  # 主机框里直接写了 user@host
            user, _, host = host.rpartition("@")
        for label, value in (("主机", host), ("账号", user)):
            if not value:
                raise ValueError(f"请填写{label}")
            if any(char.isspace() or char in "@/" for char in value):
                raise ValueError(f"{label}不合法：{value}")
        if port and not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
            raise ValueError("端口应为 1-65535 的数字")
        return RemoteTarget(
            host=host,
            user=user,
            port=int(port) if port else None,
            path=self._value("remote-path") or "~",
        )

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._start()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "connect":
            self._start()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)  # 正在连接的 worker 随屏幕一起取消，并在后台关掉连接

    def _start(self) -> None:
        if self.connecting:
            return
        try:
            target = self._build_target()
        except ValueError as exc:
            self._show(str(exc), error=True)
            return
        password = self.query_one("#remote-password", Input).value or os.environ.get(PASSWORD_ENV)
        self.connecting = True
        self.query_one("#connect", Button).disabled = True
        self._show(f"正在连接 {target.origin} …")
        self._connect(target, password)

    @work(exclusive=True)
    async def _connect(self, target: RemoteTarget, password: str | None) -> None:
        loop = asyncio.get_running_loop()
        workspace = RemoteWorkspace(
            target,
            password=password,
            # 部署进度来自连接线程，转回界面线程显示
            notice=lambda text: loop.call_soon_threadsafe(self._show, text) and None,
        )
        try:
            await workspace.start_async()
        except asyncio.CancelledError:
            close_in_background(workspace)
            raise
        except Exception as exc:
            close_in_background(workspace)
            _log.warning("远程连接失败 %s：%s", target.origin, exc)
            text = str(exc) if isinstance(exc, RemoteError) else f"连接失败：{exc!r}"
            if "Permission denied" in text:
                hint = "请检查账号和密码" if password else "密钥登录被拒绝，请填写密码"
                text = f"{hint}。\n{text}"
            self._show(text, error=True)
            self.connecting = False
            self.query_one("#connect", Button).disabled = False
            self.query_one("#remote-password", Input).focus()
            return
        self.dismiss(workspace)


class RemoteFolderScreen(ModalScreen[str | None]):
    """在已连接的远端上选工作区：回车进入目录，选第一项确定；也可以直接输入路径。"""

    DEFAULT_CSS = """
    RemoteFolderScreen { align: center middle; }
    RemoteFolderScreen > Vertical { width: 76; max-width: 94%; height: auto;
        border: round $primary; background: $surface; padding: 1 2; }
    RemoteFolderScreen Input { height: 1; border: none; padding: 0 1; margin-bottom: 1; }
    RemoteFolderScreen Input:focus { border: none; background: $primary 20%; }
    RemoteFolderScreen OptionList { height: 16; border: none; }
    RemoteFolderScreen #folder-status { height: auto; max-height: 4; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "取消")]

    def __init__(self, workspace: RemoteWorkspace) -> None:
        super().__init__()
        self.workspace = workspace
        self.folder = str(workspace.root)

    def compose(self) -> ComposeResult:
        with Vertical() as card:
            card.border_title = f"选择工作区 · {self.workspace.target.origin}"
            yield Input(self.folder, placeholder="输入目录后回车", id="folder-path")
            yield OptionList(id="folder-list", markup=False)
            yield Static("", id="folder-status", markup=False)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()
        self._browse(self.folder)

    def action_cancel(self) -> None:
        self.dismiss(None)

    @work(exclusive=True)
    async def _browse(self, path: str) -> None:
        status = self.query_one("#folder-status", Static)
        try:
            self.folder, names = await self.workspace.browse(path)
        except Exception as exc:
            status.update(Text(str(exc), style="#f85149"))
            return
        self.query_one(Input).value = self.folder
        listing = self.query_one(OptionList)
        listing.clear_options()
        listing.add_option(Option(f"✓ 使用此目录：{self.folder}", id=_USE_FOLDER))
        if self.folder != "/":
            listing.add_option(Option("../", id="dir:.."))
        for name in names:
            if not name.startswith("."):  # 隐藏目录可以在输入框里直接写
                listing.add_option(Option(f"{name}/", id=f"dir:{name}"))
        listing.highlighted = 0
        status.update(Text("Enter 进入目录或确定 · Esc 取消", style="dim"))

    @on(Input.Submitted)
    def _typed(self, event: Input.Submitted) -> None:
        event.stop()
        if event.value.strip():
            self._browse(event.value.strip())
            self.query_one(OptionList).focus()

    @on(OptionList.OptionSelected)
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        option_id = event.option_id or ""
        if option_id == _USE_FOLDER:
            self.dismiss(self.folder)
        else:
            self._browse(f"{self.folder.rstrip('/')}/{option_id.removeprefix('dir:')}")
