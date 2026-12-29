"""跨平台适配、外部工具缺失快速失败、合理超时与来源独立代理/保存前测试回归测试。"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.agent import git_state, ipc, search_tools, ssh_tool
from xsgent.agent.tools import ToolContext, ToolError, ToolRegistry
from xsgent.app import branch_recovery
from xsgent.app import providers as provider_service
from xsgent.app.view import files as view_files
from xsgent.config import (
    DEFAULT_PROVIDER_ID,
    ProviderConfig,
    Settings,
    build_provider,
    resolve_provider_proxy,
)
from xsgent.remote import client as remote_client
from xsgent.remote.protocol import RemoteError
from xsgent.remote.target import RemoteTarget


def _make_context(root: Path) -> ToolContext:
    return ToolContext(root=root)


def test_remote_windows_no_getuid_no_controlmaster_and_cmd_askpass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_client, "_is_windows", lambda: True)
    monkeypatch.setattr(
        remote_client.shutil, "which", lambda cmd: r"C:\Windows\System32\OpenSSH\ssh.exe"
    )
    ws = remote_client.RemoteWorkspace(
        RemoteTarget(host="devbox", user="dev", port=22, path="~"),
        password="secret",
    )
    try:
        assert ws._control_path() is None
        argv = ws.ssh_argv("echo hi")
        assert argv[0] == "ssh"
        assert f"ConnectTimeout={remote_client.SSH_CONNECT_TIMEOUT_SECONDS}" in argv
        assert not any(part.startswith("ControlMaster=") for part in argv)
        assert not any(part.startswith("ControlPath=") for part in argv)
        assert not any(part.startswith("ControlPersist=") for part in argv)

        env = ws._ssh_env()
        askpass = Path(env["SSH_ASKPASS"])
        assert askpass.name == "askpass.cmd"
        assert askpass.is_file()
        assert (askpass.parent / "askpass.py").is_file()
        assert env[remote_client.PASSWORD_ENV] == "secret"
    finally:
        ws.close()


def test_remote_missing_ssh_fast_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_client, "_is_windows", lambda: True)
    monkeypatch.setattr(remote_client.shutil, "which", lambda cmd: None)
    ws = remote_client.RemoteWorkspace(RemoteTarget(host="devbox", user="dev", port=22, path="~"))
    with pytest.raises(RemoteError, match="未在 PATH 中找到 ssh 可执行文件"):
        ws.ssh_argv("echo hi")


def test_search_tools_timeout_constants() -> None:
    assert search_tools.SEARCH_TIMEOUT_SECONDS == 12.0
    assert search_tools.GLOB_TIMEOUT_SECONDS == 10.0
    assert search_tools.LIST_DIR_TIMEOUT_SECONDS == 8.0


def test_grep_python_skips_windows_appdata_and_early_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "AppData" / "Local").mkdir(parents=True)
    (tmp_path / "AppData" / "Local" / "noise.txt").write_text("getuid\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    for idx in range(10):
        (tmp_path / "src" / f"f{idx:02d}.py").write_text(
            f"line1 getuid {idx}\nline2 getuid {idx}\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(search_tools, "_ripgrep", lambda: None)
    ctx = _make_context(tmp_path)
    args = search_tools.GrepArgs(pattern="getuid", output_mode="content", head_limit=3)
    lines = search_tools._grep_python(args, [tmp_path], ctx)
    assert all("AppData" not in line for line in lines)
    assert len(lines) == 4  # head_limit + 1 早停，避免扫完整棵树


def test_search_tools_python_fallbacks_enforce_deadline(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("hello world\n", encoding="utf-8")
    ctx = _make_context(tmp_path)

    with pytest.raises(ToolError, match="搜索超时"):
        search_tools._grep_python(
            search_tools.GrepArgs(pattern="hello", output_mode="content"),
            [tmp_path],
            ctx,
            timeout_seconds=-0.01,
        )

    with pytest.raises(ToolError, match="搜索超时"):
        search_tools._glob_python("**/*.py", tmp_path, ctx, timeout_seconds=-0.01)

    with pytest.raises(ToolError, match="列目录超时"):
        search_tools._list_dir_python(
            tmp_path,
            search_tools.ListDirArgs(path=".", depth=2),
            ctx,
            timeout_seconds=-0.01,
        )


def test_grep_falls_back_when_rg_exec_raises_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "demo.py").write_text("needle = 1\n", encoding="utf-8")
    ctx = _make_context(tmp_path)
    monkeypatch.setattr(search_tools, "_ripgrep", lambda: "/nonexistent/rg")

    async def _raise_fnf(*args: Any, **kwargs: Any) -> list[str]:
        raise FileNotFoundError("rg missing")

    monkeypatch.setattr(search_tools, "_grep_rg", _raise_fnf)
    out = asyncio.run(search_tools._grep(search_tools.GrepArgs(pattern="needle"), ctx))
    assert "demo.py" in out


def test_ssh_tool_default_timeout_and_missing_binary_fast_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ssh_tool.SSH_DEFAULT_TIMEOUT_SECONDS == 30.0
    reg = ToolRegistry(tmp_path)
    ssh_tool.register_ssh_tool(reg)
    tool = reg.get("ssh_exec")
    assert tool is not None
    assert "30 秒" in tool.description

    monkeypatch.setattr(ssh_tool.shutil, "which", lambda cmd: None)
    ctx = _make_context(tmp_path)
    with pytest.raises(ToolError, match="未在 PATH 中找到 ssh 可执行文件"):
        asyncio.run(
            ssh_tool._ssh_exec(
                ssh_tool.SshExecArgs(host="user@example.com", command="uname -a"),
                ctx,
                ssh_tool.SSH_DEFAULT_TIMEOUT_SECONDS,
            )
        )


def test_git_state_timeout_and_missing_git_fast_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert git_state.GIT_TIMEOUT == 30
    repo = git_state.Repo(root=tmp_path)

    def _raise_fnf(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", _raise_fnf)
    with pytest.raises(git_state.GitStateError, match="未在 PATH 中找到 git 可执行文件"):
        repo.run("status")


def test_branch_recovery_lock_cross_platform(tmp_path: Path) -> None:
    with branch_recovery._recovery_lock(tmp_path):
        assert (tmp_path / branch_recovery.LOCK_RELATIVE_PATH).exists()


def test_ipc_fallback_dir_without_getuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(ipc.os, "getuid", raising=False)
    fallback = ipc._fallback_ipc_dir(tmp_path)
    assert "xsgent-0" in str(fallback)


def test_view_files_git_missing_fast_fail_and_walk_skips_appdata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "AppData" / "Roaming").mkdir(parents=True)
    (tmp_path / "AppData" / "Roaming" / "skip.txt").write_text("x", encoding="utf-8")
    (tmp_path / "keep.py").write_text("y", encoding="utf-8")
    listed = view_files.walk_files(tmp_path, tmp_path)
    assert "keep.py" in listed
    assert all("AppData" not in item for item in listed)

    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    with pytest.raises(ValueError, match="未在 PATH 中找到 git 可执行文件"):
        asyncio.run(view_files.git_bytes(tmp_path, "status"))


def test_provider_proxy_modes_and_validation() -> None:
    settings = Settings(api_key=SecretStr("sk-global"), proxy="http://127.0.0.1:7890")

    inherit = build_provider(
        {"id": "p-inherit", "base_url": "https://api.example.com/v1", "proxy_mode": "inherit"}
    )
    assert resolve_provider_proxy(settings, inherit) == ("http://127.0.0.1:7890", True)

    custom = build_provider(
        {
            "id": "p-custom",
            "base_url": "https://api.example.com/v1",
            "proxy_mode": "custom",
            "proxy": "socks5://127.0.0.1:1080",
        }
    )
    assert resolve_provider_proxy(settings, custom) == ("socks5://127.0.0.1:1080", True)

    direct = build_provider(
        {"id": "p-direct", "base_url": "https://api.example.com/v1", "proxy_mode": "direct"}
    )
    assert resolve_provider_proxy(settings, direct) == (None, False)

    with pytest.raises(ValueError, match="已选择自定义代理"):
        build_provider(
            {"id": "p-bad", "base_url": "https://api.example.com/v1", "proxy_mode": "custom"}
        )

    parsed = provider_service.parse_provider(
        {
            "id": "p-form",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "sk-123",
            "proxyMode": "custom",
            "proxy": "http://127.0.0.1:8080",
        },
        (),
    )
    row = provider_service.provider_row(parsed)
    assert row["proxyMode"] == "custom"
    assert row["proxy"] == "http://127.0.0.1:8080"


def test_default_provider_unsaved_key_and_proxy_used_before_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 模拟 settings.api_key 为空（尚未保存），表单填入新 key 与新代理直接点击测试/获取模型
    saved_settings = Settings(api_key=SecretStr(""), proxy=None)
    unsaved_default = ProviderConfig(
        id=DEFAULT_PROVIDER_ID,
        name="默认",
        api="openai-chat",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-unsaved-key"),
        proxy_mode="custom",
        proxy="http://127.0.0.1:7890",
        source="config",
    )
    captured: dict[str, Any] = {}

    async def fake_fetch_models(
        settings: Settings,
        *,
        base_url: str | None = None,
        proxy: str | None = None,
        trust_env: bool = True,
        api_key: str | None = None,
    ) -> list[str]:
        captured.update(base_url=base_url, proxy=proxy, trust_env=trust_env, api_key=api_key)
        return ["gpt-test"]

    monkeypatch.setattr(model_catalog, "fetch_models", fake_fetch_models)
    models = asyncio.run(model_catalog.fetch_provider_models(saved_settings, unsaved_default))
    assert models == ["gpt-test"]
    assert captured["api_key"] == "sk-unsaved-key"
    assert captured["proxy"] == "http://127.0.0.1:7890"
    assert captured["trust_env"] is True


def test_provider_presets_include_common_platforms() -> None:
    presets = {item["id"]: item for item in provider_service.provider_presets()}
    assert presets["google-ai-studio"]["api"] == "gemini"
    assert (
        presets["google-ai-studio"]["baseUrl"]
        == "https://generativelanguage.googleapis.com/v1beta"
    )
    assert presets["google-ai-studio"]["proxyMode"] == "inherit"
    assert presets["deepseek"]["baseUrl"] == "https://api.deepseek.com"
    assert presets["kimi"]["baseUrl"] == "https://api.moonshot.cn/v1"
    assert presets["glm"]["baseUrl"] == "https://open.bigmodel.cn/api/paas/v4"
    assert presets["opencode-go"]["baseUrl"] == "https://opencode.ai/inference/go/openai/v1"
    assert presets["command-code"]["baseUrl"] == "https://api.commandcode.ai/provider/v1"
    assert presets["openrouter"]["baseUrl"] == "https://openrouter.ai/api/v1"
    assert presets["deepseek"]["proxyMode"] == "inherit"
    assert presets["openrouter"]["proxyMode"] == "inherit"
