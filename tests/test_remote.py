"""0007 远程工作区：协议、宿主、客户端（本机子进程代替 ssh）、远程注册表与提示词远端化。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.tools import ToolError, build_default_registry
from xsgent.remote.bundle import Deployment, Probe
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.host import Host, serve
from xsgent.remote.protocol import decode, encode, policy_from_json, policy_to_json
from xsgent.remote.registry import build_remote_registry
from xsgent.remote.target import RemoteTarget

# ---- 目标解析 -------------------------------------------------------------------


def test_target_parse_forms() -> None:
    scp = RemoteTarget.parse("user@10.0.0.5:/srv/repo")
    assert (scp.user, scp.host, scp.path, scp.port) == ("user", "10.0.0.5", "/srv/repo", None)
    assert scp.destination == "user@10.0.0.5"
    home = RemoteTarget.parse("box:proj/sub")
    assert home.user is None and home.remote_path == "~/proj/sub"
    assert RemoteTarget.parse("box:").remote_path == "~"
    url = RemoteTarget.parse("ssh://u@h:2222/opt/x")
    assert (url.user, url.host, url.port, url.path) == ("u", "h", 2222, "/opt/x")
    assert RemoteTarget.parse("ssh://u@h/~/w").path == "~/w"
    with pytest.raises(ValueError):
        RemoteTarget.parse("no-colon-here")


def test_policy_round_trip(tmp_path: Path) -> None:
    policy = SandboxExecutionPolicy(
        SandboxMode.READ_ONLY, tmp_path, additional_writable_roots=(tmp_path / "x",), session_id="s"
    )
    assert policy_from_json(json.loads(json.dumps(policy_to_json(policy)))) == policy


def test_probe_parse_picks_new_enough_python() -> None:
    probe = Probe.parse(
        "MACHINE=x86_64\nSYSTEM=Linux\nBASE=/home/u/.cache/xsgent-host\n"
        "PY=/usr/bin/python3 3.10\nHAVE=app-abc\n"
    )
    assert probe.usable_python() is None and "app-abc" in probe.have
    probe.pythons.append(("/opt/py/bin/python3.12", (3, 12)))
    assert probe.usable_python() == ("/opt/py/bin/python3.12", (3, 12))


def test_deployment_command_quotes_root() -> None:
    command = Deployment("/b/py/bin/python3", "/b/app-1", ()).host_command("~/my dir")
    assert "PYTHONPATH=/b/app-1:/b/app-1/deps" in command
    assert "--root '~/my dir'" in command


# ---- 宿主（进程内） ---------------------------------------------------------------


async def _roundtrip(host: Host, requests: list[dict[str, object]]) -> list[dict[str, object]]:
    reader = asyncio.StreamReader()
    for request in requests:
        reader.feed_data(encode(request))  # type: ignore[arg-type]
    reader.feed_eof()
    out: list[dict[str, object]] = []

    async def write(data: bytes) -> None:
        out.append(decode(data))

    await serve(host, reader, write)
    return out


async def test_host_execute_and_errors(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", "utf-8")
    host = Host(tmp_path, build_default_registry(tmp_path))
    responses = await _roundtrip(
        host,
        [
            {"id": 1, "method": "hello"},
            {
                "id": 2,
                "method": "execute",
                "params": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
            },
            {"id": 3, "method": "execute", "params": {"name": "read_file", "arguments": "{}"}},
            {"id": 4, "method": "nope"},
            {"id": 5, "method": "stat", "params": {"path": "a.txt"}},
        ],
    )
    by_id = {r["id"]: r for r in responses}
    hello = by_id[1]["result"]
    assert isinstance(hello, dict) and "read_file" in hello["tools"]
    assert "hello" in str(by_id[2]["result"])
    assert by_id[3]["error"]["type"] == "ToolError"  # type: ignore[index]
    assert "未知方法" in by_id[4]["error"]["message"]  # type: ignore[index]
    assert by_id[5]["result"][1] == 6  # type: ignore[index]


# ---- 客户端 + 注册表（本机子进程代替 ssh） ------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path):  # type: ignore[no-untyped-def]
    root = tmp_path / "remote-ws"
    root.mkdir()
    (root / "main.c").write_text("int main(void) { return 0; }\n", "utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=False)
    target = RemoteTarget(host="local-test", path=str(root))
    ws = RemoteWorkspace(
        target,
        launcher=lambda: [sys.executable, "-m", "xsgent.remote.host", "--root", str(root)],
    )
    ws.start()
    yield ws
    ws.close()


def test_remote_registry_forwards_tools(workspace: RemoteWorkspace) -> None:
    registry = build_remote_registry(workspace)
    root = workspace.root
    assert registry.remote is workspace
    assert registry.get("calculate") is not None  # 纯计算留在本地
    tool = registry.get("read_file")
    assert tool is not None and tool.source == "remote:local-test"

    async def scenario() -> None:
        text = await registry.execute("read_file", json.dumps({"path": "main.c"}))
        assert "int main" in text
        # 读后写校验在远端成立：没读过的已存在文件不能直接覆盖
        (root / "other.c").write_text("x\n", "utf-8")
        with pytest.raises(ToolError, match="还没有读过"):
            await registry.execute("write_file", json.dumps({"path": "other.c", "content": "y\n"}))
        await registry.execute(
            "edit_file",
            json.dumps({"path": "main.c", "old_string": "return 0", "new_string": "return 1"}),
        )
        assert "return 1" in (root / "main.c").read_text("utf-8")
        found = await registry.execute("grep", json.dumps({"pattern": "return 1"}))
        assert "main.c" in found
        out = await registry.execute("run_command", json.dumps({"command": "pwd"}))
        assert str(root) in out
        # 越界路径在远端被拒
        with pytest.raises(ToolError, match="越界"):
            await registry.execute("read_file", json.dumps({"path": "/etc/hostname"}))

    asyncio.run(scenario())


def test_remote_read_only_policy_blocks_writes(workspace: RemoteWorkspace) -> None:
    registry = build_remote_registry(workspace)
    policy = SandboxExecutionPolicy(SandboxMode.READ_ONLY, workspace.root)
    with pytest.raises(ToolError):
        asyncio.run(
            registry.execute(
                "write_file", json.dumps({"path": "new.txt", "content": "x"}), policy=policy
            )
        )
    assert not (workspace.root / "new.txt").exists()


def test_concurrent_calls_share_one_connection(workspace: RemoteWorkspace) -> None:
    registry = build_remote_registry(workspace)

    async def scenario() -> list[str]:
        calls = [
            registry.execute("run_command", json.dumps({"command": f"sleep 0.3; echo n{i}"}))
            for i in range(4)
        ]
        return await asyncio.gather(*calls)

    started = asyncio.run(asyncio.wait_for(scenario(), 10))
    assert all(f"n{i}" in out for i, out in enumerate(started))


def test_reconnects_after_host_dies(workspace: RemoteWorkspace) -> None:
    workspace.kill_connection_for_test()
    assert workspace.call_sync("ping") == "pong"


def test_prompt_uses_remote_context(workspace: RemoteWorkspace) -> None:
    from xsgent.agent.loop import compose_system_prompt
    from xsgent.agent.session import SessionStore

    registry = build_remote_registry(workspace)
    store = SessionStore(workspace.root.parent / "sessions")
    session = store.create(workspace.root)
    session.permission = PermissionState(SandboxMode.WORKSPACE_WRITE)
    prompt = compose_system_prompt(session, registry)
    assert "Remote workspace via SSH" in prompt
    assert "AGENTS.md first" in prompt  # 远端还没有 AGENTS.md
    (workspace.root / "AGENTS.md").write_text("remote rules here", "utf-8")
    prompt = compose_system_prompt(session, registry)
    assert "remote rules here" in prompt and "AGENTS.md first" not in prompt


def test_host_start_failure_is_readable(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    ws = RemoteWorkspace(
        RemoteTarget(host="local-test", path=str(missing)),
        launcher=lambda: [sys.executable, "-m", "xsgent.remote.host", "--root", str(missing)],
    )
    try:
        with pytest.raises(Exception, match="工作区目录不存在"):
            ws.start()
    finally:
        ws.close()


def test_cli_remote_option_swaps_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--remote 选项把命令拿到的 cwd 换成远端工作区根（且不递归包装自己）。"""
    import click
    from click.testing import CliRunner

    from xsgent import cli
    from xsgent.remote import active

    root = tmp_path / "ws"
    root.mkdir()
    seen: list[Path] = []

    def fake_connect(ctx: click.Context, param: click.Parameter, value: str | None) -> None:
        del ctx, param
        if value:
            ws = RemoteWorkspace(RemoteTarget.parse(value))
            ws.hello = {"root": str(root)}
            active.set_active(ws)

    monkeypatch.setattr(cli, "_connect_remote", fake_connect)

    @click.command()
    @cli._common_options
    def probe(cwd: Path, **_: object) -> None:
        seen.append(cwd)

    try:
        result = CliRunner().invoke(probe, ["--remote", "h:/x"])
    finally:
        active.set_active(None)
    assert result.exit_code == 0, result.output
    assert seen == [root]


def test_explorer_uses_remote_workspace(workspace: RemoteWorkspace) -> None:
    """TUI 文件浏览器：列目录、预览、git 都经远端宿主（这里宿主跑在本机子进程里）。"""
    from xsgent.remote import active
    from xsgent.tui import explorer

    root = workspace.root
    (root / "sub").mkdir()
    (root / "sub" / "note.md").write_text("# remote note\n", "utf-8")
    active.set_active(workspace)
    try:
        assert explorer._remote(root) is workspace
        names = [(path.name, is_dir) for path, is_dir in explorer._entries(root, root)]
        assert ("sub", True) in names and ("main.c", False) in names
        key = explorer._cache_key(root, root / "sub" / "note.md")
        document = explorer._load_file(root, key)
        assert "remote note" in "\n".join(document.lines)
        with pytest.raises(ValueError):
            explorer._entries(root, root.parent)
        with pytest.raises(ValueError):
            explorer._cache_key(root, root / "sub")
        status = asyncio.run(explorer._git(root, "status", "--porcelain"))
        assert b"main.c" in status or b"sub/" in status
        with pytest.raises(Exception, match="不允许"):
            asyncio.run(workspace.exec(["rm", "-rf", str(root)]))
        argv = workspace.editor_argv(root / "main.c")
        assert argv[:2] == ["ssh", "-t"] and "-T" not in argv
    finally:
        active.set_active(None)
    assert explorer._remote(root) is None


def test_password_goes_through_askpass_env_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """密码只进 ssh 子进程的环境变量：askpass 脚本与 argv 里都没有密码，也不开 BatchMode。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "h"))
    secret = "s3cr3t-pw"
    ws = RemoteWorkspace(RemoteTarget.parse("u@h:/w"), password=secret)
    try:
        argv = ws.ssh_argv("true")
        assert secret not in " ".join(argv) and "BatchMode=yes" not in argv
        env = ws.ssh_env()
        assert env["XSGENT_SSH_PASSWORD"] == secret and env["SSH_ASKPASS_REQUIRE"] == "force"
        script = Path(env["SSH_ASKPASS"])
        assert secret not in script.read_text("utf-8") and script.stat().st_mode & 0o077 == 0
        result = subprocess.run([str(script)], env=env, capture_output=True, text=True, check=True)
        assert result.stdout.strip() == secret
    finally:
        ws.close()
    assert not script.exists()  # 关闭后临时目录清理
    keyed = RemoteWorkspace(RemoteTarget.parse("u@h:/w"))
    assert "BatchMode=yes" in keyed.ssh_argv("true")


def test_control_path_falls_back_when_home_is_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / ("x" * 80)))
    ws = RemoteWorkspace(RemoteTarget.parse("u@h:/w"))
    path = next(a.split("=", 1)[1] for a in ws.ssh_argv("true") if a.startswith("ControlPath="))
    assert len(path) - len("%C") + 40 + 17 < 104
