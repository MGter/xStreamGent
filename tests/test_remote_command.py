"""/remote 斜杠命令：连接表单、目录选择、断开，以及远端/本机会话不串机器。

本机子进程代替 ssh：把“启动宿主的命令”换成直接在本机运行宿主。
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import SecretStr
from textual.widgets import Input, OptionList, Static

from xsgent import cli
from xsgent.agent.session import SessionStore, fork_session
from xsgent.config import Settings
from xsgent.remote import active
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.protocol import RemoteError
from xsgent.remote.target import RemoteTarget
from xsgent.tui.app import XsgentApp
from xsgent.tui.preferences import WorkspaceState, last_session
from xsgent.tui.remote_screens import RemoteConnectScreen, RemoteFolderScreen
from xsgent.tui.widgets import WORKSPACE_OPTION_PREFIX, PromptInput


@pytest.fixture
def remote_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """“远端”主目录，含 proj 子目录；宿主在本机子进程里跑。"""
    home = tmp_path / "remote-home"
    (home / "proj").mkdir(parents=True)
    (home / "proj" / "far.txt").write_text("on remote\n", "utf-8")
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.delenv("XSGENT_SSH_PASSWORD", raising=False)

    def command(self: RemoteWorkspace) -> list[str]:
        if self.target.host == "denied" and self._password != "pw":
            raise RemoteError("Permission denied (publickey,password)")
        root = self.target.remote_path.replace("~", str(home), 1)
        return [sys.executable, "-m", "xsgent.remote.host", "--root", root]

    monkeypatch.setattr(RemoteWorkspace, "_command", command)
    yield home
    workspace = active.active()
    active.set_active(None)
    if workspace is not None:
        workspace.close()


def _app(local: Path) -> XsgentApp:
    local.mkdir(exist_ok=True)
    store = SessionStore()
    settings = Settings(
        api_key=SecretStr("test-key"), base_url="https://example.test/v1", model="m"
    )
    return XsgentApp(settings=settings, root=local, store=store, session=store.create(local))


async def _until(pilot: Any, condition: Callable[[], bool]) -> None:
    for _ in range(200):
        await pilot.pause(0.05)
        if condition():
            return
    raise AssertionError("等待超时")


async def _submit(app: XsgentApp, pilot: Any, text: str) -> None:
    app.query_one("#prompt", PromptInput).value = text
    app.query_one("#prompt", PromptInput).focus()
    await pilot.press("enter")


def test_login_spec_and_origin() -> None:
    target = RemoteTarget.parse_login("user@10.0.0.5")
    assert (target.destination, target.path) == ("user@10.0.0.5", "~")
    assert RemoteTarget.parse_login("ssh://u@h:22/x").origin == "ssh://u@h:22"
    with pytest.raises(ValueError):
        RemoteTarget.parse_login("-oProxyCommand=x")


async def test_connect_without_password_then_pick_folder_and_leave(
    remote_home: Path, tmp_path: Path
) -> None:
    """只填主机和账号：连上后选目录，在远端开新会话；/remote off 回到原来的本机会话。"""
    local = tmp_path / "local"
    app = _app(local)
    local_id = app.session.id
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/remote")
        await _until(pilot, lambda: isinstance(app.screen, RemoteConnectScreen))
        focused = app.screen.query_one("#remote-host", Input)
        assert focused.has_focus and focused.content_size.height == 1  # 边框不能挤掉输入内容
        focused.value = "box"
        await pilot.press("enter")
        await pilot.pause()
        assert "请填写账号" in str(app.screen.query_one("#remote-status", Static).render())
        app.screen.query_one("#remote-user", Input).value = "user"
        await pilot.press("enter")
        await _until(
            pilot,
            lambda: (
                isinstance(app.screen, RemoteFolderScreen) and bool(app.screen.query(OptionList))
            ),
        )
        listing = app.screen.query_one(OptionList)
        await _until(pilot, lambda: listing.option_count == 3)  # 使用此目录、../、proj/
        await pilot.press("down", "down", "enter")
        await _until(pilot, lambda: "proj" in str(listing.get_option_at_index(0).prompt))
        await pilot.press("enter")
        await _until(pilot, lambda: app.session.id != local_id and len(app.screen_stack) == 1)

        root = remote_home / "proj"
        assert app._root == root and app.session.remote == "ssh://user@box"
        registry = active.workspace_registry(app._view.root)
        assert registry.remote is active.active()
        assert "on remote" in await registry.execute("read_file", '{"path": "far.txt"}')
        assert active.workspace_registry(local).remote is None  # 本机会话仍在本机执行
        assert active.workspace_registry(root / "sub").remote is None

        remote_id = app.session.id
        # 远端会话说过话：/remote off 切走时不会被当作空会话删掉，后面还要用它
        app.session.append_message({"role": "user", "content": "在远端"})
        app.action_explore("sessions")
        rows = app.query_one("#sessions", OptionList)
        await _until(
            pilot,
            lambda: (
                sum(
                    1
                    for opt in rows.options
                    if not (opt.id or "").startswith(WORKSPACE_OPTION_PREFIX)
                )
                == 2
            ),
        )
        assert "[remote]" in str(rows.get_option(remote_id).prompt)
        headers = [
            str(opt.prompt)
            for opt in rows.options
            if (opt.id or "").startswith(WORKSPACE_OPTION_PREFIX)
        ]
        assert any("box" in h for h in headers)
        assert "[remote]" not in str(rows.get_option(local_id).prompt)
        await _until(pilot, lambda: not app._remote_busy)
        await _submit(app, pilot, "/remote off")
        await _until(pilot, lambda: app.session.id == local_id and not app._remote_busy)
        assert active.active() is None and app._root == local
        assert remote_id not in app._views
        # 断开后不能把远端会话当本机会话打开（路径在本机恰好存在也不行）
        await app._activate_session(app._store.load(remote_id), resumed=True)
        assert app.session.id == local_id


async def test_denied_key_asks_for_password_and_cancel_keeps_local(
    remote_home: Path, tmp_path: Path
) -> None:
    """密钥被拒时留在表单提示填密码；取消后什么都不变；补上密码后能连上，密码不落盘。"""
    app = _app(tmp_path / "local")
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()

        async def attempt() -> Static:
            await _until(pilot, lambda: not app._remote_busy)
            await _submit(app, pilot, "/remote user@denied:~/proj")
            await _until(pilot, lambda: isinstance(app.screen, RemoteConnectScreen))
            status = app.screen.query_one("#remote-status", Static)
            await pilot.press("enter")
            await _until(pilot, lambda: "请填写密码" in str(status.render()))
            return status

        await attempt()
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: not app._remote_busy)
        assert active.active() is None and app.session.remote is None

        await attempt()
        await pilot.press("p", "w", "enter")
        await _until(pilot, lambda: app.session.remote is not None and not app._remote_busy)
        assert app._root == remote_home / "proj"
    saved = [p for p in (tmp_path / "xsgent-home").rglob("*") if p.is_file()]
    assert saved and not any(b'"pw"' in p.read_bytes() for p in saved)


async def test_selecting_remote_session_reconnects(remote_home: Path, tmp_path: Path) -> None:
    """在列表里选中未连接的远端会话：自动连接并打开；同机换目录不弹表单；密钥被拒可补密码。"""
    app = _app(tmp_path / "local")
    (remote_home / "other").mkdir()
    proj, other = (
        app._store.create(remote_home / name, remote="ssh://box") for name in ("proj", "other")
    )
    locked = app._store.create(remote_home / "proj", remote="ssh://user@denied")
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()

        async def choose(session_id: str) -> None:
            await _until(pilot, lambda: not app._remote_busy)
            app.action_explore("sessions")
            app.refresh_sessions()
            rows = app.query_one("#sessions", OptionList)
            await _until(pilot, lambda: session_id in {option.id for option in rows.options})
            rows.highlighted = rows.get_option_index(session_id)
            rows.action_select()

        for session in (proj, other):
            await choose(session.id)
            await _until(pilot, lambda wanted=session.id: app.session.id == wanted)
            workspace = active.active()
            assert workspace is not None and str(workspace.root) == session.cwd
            assert active.workspace_registry(app._view.root).remote is workspace

        await choose(locked.id)
        await _until(pilot, lambda: isinstance(app.screen, RemoteConnectScreen))
        status = app.screen.query_one("#remote-status", Static)
        await _until(pilot, lambda: "请填写密码" in str(status.render()))
        assert app.screen.query_one("#remote-host", Input).disabled
        assert app.session.id == other.id  # 没连上之前留在原会话
        await pilot.press("p", "w", "enter")
        await _until(pilot, lambda: app.session.id == locked.id)


async def test_running_remote_session_blocks_switch(remote_home: Path, tmp_path: Path) -> None:
    """远端会话还在跑时不能断开，避免把它的连接抽走。"""
    app = _app(tmp_path / "local")
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        workspace = RemoteWorkspace(RemoteTarget.parse("user@box:~/proj"))
        await workspace.start_async()
        await app._enter_remote(workspace)
        app._view.worker = app.run_worker(asyncio.sleep(60), exit_on_error=False)
        await _submit(app, pilot, "/remote off")
        await pilot.pause(0.2)
        assert active.active() is workspace
        app._view.worker.cancel()
        app._view.worker = None


def test_session_records_machine(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session = store.create(Path("/srv/x"), remote="ssh://u@h")
    assert store.load(session.id).remote == "ssh://u@h"
    assert fork_session(session, 0).remote == "ssh://u@h"
    here = store.create(Path("/srv/x"))
    assert store.load(here.id).remote is None
    # --continue 按机器 + 目录找，路径同名也不串
    assert store.latest(Path("/srv/x")).id == here.id
    assert store.latest(Path("/srv/x"), remote="ssh://u@h").remote


def test_chat_remote_command(
    remote_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行模式：密钥被拒才问密码；cd 换目录；off 回到本机目录。"""

    class Recorder:
        lines: list[str]

        def __init__(self) -> None:
            self.lines = []

        def info(self, text: str, **_: object) -> None:
            self.lines.append(text)

        error = info

    out: Any = Recorder()
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    answers = iter(["user@denied", "pw"])
    monkeypatch.setattr(cli.click, "prompt", lambda *_a, **_k: next(answers))
    assert cli._chat_remote_command("", tmp_path, out) == remote_home
    assert cli._chat_remote_command("cd", tmp_path, out) is None
    assert any("proj/" in line for line in out.lines)
    assert cli._chat_remote_command("cd proj", tmp_path, out) == remote_home / "proj"
    assert cli._chat_remote_command("cd nope", tmp_path, out) is None  # 失败时保持原连接
    assert active.workspace_for(remote_home / "proj") is not None
    assert cli._chat_remote_command("off", tmp_path, out) == tmp_path
    assert active.active() is None


@pytest.mark.parametrize("command", ["resume", "chat", "run", "tui"])
def test_cli_resume_connects_to_session_machine(
    remote_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """命令行恢复远端会话：先连上它所在的机器和目录，工作区不会落到本机当前目录。"""
    local = tmp_path / "local"
    local.mkdir()
    settings = Settings(api_key=SecretStr("k"), base_url="https://example.test/v1", model="m")
    monkeypatch.setattr(cli, "_load_settings", lambda: settings)
    seen: list[Path] = []

    async def turn(_settings: Any, _question: str, registry: Any, *_a: Any, **_k: Any) -> str:
        assert "on remote" in await registry.execute("read_file", '{"path": "far.txt"}')
        seen.append(registry.remote.root)
        return "ok"

    monkeypatch.setattr(cli, "_run_agent_turn", turn)
    monkeypatch.setattr(cli, "_start_chat", lambda _settings, cwd, *_a, **_k: seen.append(cwd))
    monkeypatch.setattr(XsgentApp, "run", lambda self: seen.append(self._root))
    session = SessionStore().create(remote_home / "proj", remote="ssh://user@box")
    picked = {
        "resume": ["resume", session.id],
        "chat": ["chat", "--resume", session.id],
        "run": ["run", "--session", session.id, "问题"],
        "tui": ["tui", "--resume", session.id],
    }[command]
    result = CliRunner().invoke(cli.main, [*picked, "--cwd", str(local)])
    assert result.exit_code == 0, result.output
    assert seen == [remote_home / "proj"]
    workspace = active.active()
    assert workspace is not None and workspace.target.origin == "ssh://user@box"


def test_session_root_checks_machine_and_directory(remote_home: Path, tmp_path: Path) -> None:
    """同机换目录沿用连接；另一台机器、密钥被拒、目录不存在都报错，且不改动当前连接。"""
    store = SessionStore()
    (remote_home / "other").mkdir()

    def session(origin: str, name: str) -> Any:
        return store.create(remote_home / name, remote=origin)

    assert cli._session_root(store.create(tmp_path), tmp_path) == tmp_path
    with pytest.raises(cli.click.ClickException, match="Permission denied"):
        cli._session_root(session("ssh://user@denied", "proj"), tmp_path)
    assert active.active() is None
    assert cli._session_root(session("ssh://box", "proj"), tmp_path) == remote_home / "proj"
    assert cli._session_root(session("ssh://box", "other"), tmp_path) == remote_home / "other"
    current = active.active()
    with pytest.raises(cli.click.ClickException, match="不是同一台机器"):
        cli._session_root(session("ssh://elsewhere", "proj"), tmp_path)
    with pytest.raises(cli.click.ClickException):
        cli._session_root(session("ssh://box", "missing"), tmp_path)
    assert active.active() is current


def test_last_session_ignores_same_path_on_other_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本机目录与远端目录同名时，启动 TUI 不会把远端会话当成本机上次的会话。"""
    store = SessionStore(tmp_path / "sessions")
    far, here = store.create(tmp_path, remote="ssh://u@h"), store.create(tmp_path)
    state = WorkspaceState()
    monkeypatch.setattr(WorkspaceState, "load", lambda _root: state)
    state.session_id = far.id
    assert last_session(store, tmp_path) is None
    state.session_id = here.id
    found = last_session(store, tmp_path)
    assert found is not None and found.id == here.id
