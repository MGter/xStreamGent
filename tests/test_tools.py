"""工具层的单元测试：路径限制、参数校验、命令超时与截断。"""

from __future__ import annotations

import json  # 构造工具参数 JSON
import os  # 判断平台以选择 shell 语法
import time  # 测量命令耗时
from pathlib import Path  # 路径类型
from typing import Any  # monkeypatch 的类型

import pytest  # 测试框架

from xsgent.agent import tools
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.tools import (  # 被测对象
    ToolError,
    build_default_registry,
    truncate_output,
)


def _shell_command(windows: str, posix: str) -> str:
    """按当前平台选择测试命令（cmd.exe 与 bash 语法不同）。"""
    return windows if os.name == "nt" else posix


def _registry(root: Path, **kwargs: Any) -> Any:
    """创建带默认工具的注册表。"""
    return build_default_registry(root, **kwargs)


def test_default_schemas_and_approval_flags(tmp_path: Path) -> None:
    """内置工具都生成了 Schema，升权字段按需公布。"""
    registry = _registry(tmp_path)
    schemas = registry.schemas()

    names = {schema["function"]["name"] for schema in schemas}
    assert names == {
        "read_file",
        "write_file",
        "edit_file",
        "multi_edit",
        "run_command",
        "ssh_exec",
        "grep",
        "glob",
        "list_dir",
        "outline",
        "read_symbol",
        "find_symbol",
        "calculate",
        "data_analyze",
        "result_read",
        "result_search",
        "command_output",
        "command_kill",
        "diagnose",
        "verify",
        "task_contract_plan",
        "merge_queue_submit",
        "merge_queue_process",
        "merge_queue_status",
        "merge_queue_deliver",
        "checkpoint_create",
        "checkpoint_restore",
        "checkpoint_list",
        "task_lease_acquire",
        "task_lease_renew",
        "task_lease_validate",
        "task_lease_status",
        "failure_replay",
        "external_op_check",
        "checkpoint_fork",
        "git_bisect_locate",
        "delta_debug",
        "differential_test",
        "mutation_test",
        "property_test",
        "speculate_hypotheses",
        "record_replay",
        "git_rerere_reuse",
        "metrics_report",
    }

    # read_file 的参数 Schema 里有 path 字段
    read_schema = next(s for s in schemas if s["function"]["name"] == "read_file")
    assert "path" in read_schema["function"]["parameters"]["properties"]

    # 默认不公布升权字段；显式打开后才出现成对字段
    write_schema = next(s for s in schemas if s["function"]["name"] == "write_file")
    assert "sandbox_permissions" not in write_schema["function"]["parameters"]["properties"]
    assert "justification" not in write_schema["function"]["parameters"]["properties"]
    with_escalation = registry.schemas(include_escalation=True)
    write_with_escalation = next(
        s for s in with_escalation if s["function"]["name"] == "write_file"
    )
    properties = write_with_escalation["function"]["parameters"]["properties"]
    assert "sandbox_permissions" in properties
    assert "justification" in properties


async def test_multi_edit_sequential_single_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"a\r\nb\r\n")
    registry = _registry(tmp_path)
    await registry.execute("read_file", json.dumps({"path": path.name}))
    writes: list[bytes] = []
    original = os.replace

    def track_replace(source: Any, target: Any, *args: Any, **kwargs: Any) -> None:
        if Path(target) == path:
            writes.append(Path(source).read_bytes())
        original(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", track_replace)
    edits = [
        {"old_string": "a\nb", "new_string": "temp\ntemp"},
        {"old_string": "temp", "new_string": "done", "replace_all": True},
    ]
    result = await registry.execute("multi_edit", json.dumps({"path": path.name, "edits": edits}))
    assert writes == [b"done\r\ndone\r\n"]
    assert "替换 3 处" in result and "temp" not in result
    assert result.count("--- a/a.txt") == 1 and "-a\n-b\n+done\n+done" in result
    await registry.execute(
        "edit_file", json.dumps({"path": path.name, "old_string": "done\ndone", "new_string": "ok"})
    )


@pytest.mark.parametrize("old, new", [("missing", "x"), ("b", "x"), ("", "x"), ("b", "b")])
async def test_multi_edit_failure_preserves_file(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"a b")
    registry = _registry(tmp_path)
    await registry.execute("read_file", json.dumps({"path": path.name}))
    edits = [{"old_string": "a", "new_string": "b"}, {"old_string": old, "new_string": new}]
    with pytest.raises(ToolError, match="第 2 项"):
        await registry.execute("multi_edit", json.dumps({"path": path.name, "edits": edits}))
    assert path.read_bytes() == b"a b"


async def test_multi_edit_guards(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"a")
    registry = _registry(tmp_path)
    args = json.dumps({"path": path.name, "edits": [{"old_string": "a", "new_string": "b"}]})
    with pytest.raises(ToolError, match="参数不合法"):
        await registry.execute("multi_edit", json.dumps({"path": path.name, "edits": []}))
    with pytest.raises(ToolError, match="未读过"):
        await registry.execute("multi_edit", args)
    await registry.execute("read_file", json.dumps({"path": path.name}))
    policy = SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path)
    with pytest.raises(ToolError, match="read-only"):
        await registry.execute("multi_edit", args, policy=policy)
    path.write_bytes(b"aa")
    with pytest.raises(ToolError, match="重新 read_file"):
        await registry.execute("multi_edit", args)


async def test_read_file_returns_content(tmp_path: Path) -> None:
    """read_file 能读到工作目录内的文件。"""
    (tmp_path / "a.txt").write_text("hello 世界", encoding="utf-8")
    registry = _registry(tmp_path)

    result = await registry.execute("read_file", json.dumps({"path": "a.txt"}))

    assert result == "     1\thello 世界"


async def test_read_file_rejects_path_outside_workspace(tmp_path: Path) -> None:
    """相对路径或绝对路径越出工作目录都必须拒绝。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    registry = _registry(workspace)  # 工作目录是 ws，secret.txt 在它外面

    # 用 .. 试图跑到上级目录
    with pytest.raises(ToolError, match="路径越界"):
        await registry.execute("read_file", json.dumps({"path": "../secret.txt"}))
    # 用绝对路径直接指向外部文件
    with pytest.raises(ToolError, match="路径越界"):
        await registry.execute("read_file", json.dumps({"path": str(outside)}))


async def test_read_file_missing_and_directory(tmp_path: Path) -> None:
    """读不存在的文件或读目录，都返回可读的错误。"""
    registry = _registry(tmp_path)

    with pytest.raises(ToolError, match="文件不存在"):
        await registry.execute("read_file", json.dumps({"path": "nope.txt"}))
    with pytest.raises(ToolError, match="目录"):
        await registry.execute("read_file", json.dumps({"path": "."}))


async def test_write_file_creates_parent_dirs(tmp_path: Path) -> None:
    """write_file 会创建父目录并写入内容。"""
    registry = _registry(tmp_path)

    result = await registry.execute(
        "write_file", json.dumps({"path": "sub/dir/a.txt", "content": "新内容"})
    )

    assert (tmp_path / "sub" / "dir" / "a.txt").read_text(encoding="utf-8") == "新内容"
    assert "已写入" in result


async def test_write_file_overwrite_reports_diff(tmp_path: Path) -> None:
    """覆盖已有文件时结果附上 diff，界面能直接展开增删；内容没变时说明一句。"""
    registry = _registry(tmp_path)
    (tmp_path / "a.txt").write_text("一\n二\n", encoding="utf-8")
    await registry.execute("read_file", json.dumps({"path": "a.txt"}))  # 改已有文件前必须先读

    result = await registry.execute(
        "write_file", json.dumps({"path": "a.txt", "content": "一\n三\n"})
    )
    assert "覆盖原文件" in result
    assert "-二" in result and "+三" in result

    same = await registry.execute(
        "write_file", json.dumps({"path": "a.txt", "content": "一\n三\n"})
    )
    assert "内容与原文件相同" in same and "@@" not in same


async def test_write_file_rejects_outside_path(tmp_path: Path) -> None:
    """write_file 同样不能写到工作目录之外。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    registry = _registry(workspace)

    with pytest.raises(ToolError, match="路径越界"):
        await registry.execute("write_file", json.dumps({"path": "../evil.txt", "content": "x"}))
    assert not (tmp_path / "evil.txt").exists()


async def test_confine_false_allows_outside_workspace(tmp_path: Path) -> None:
    """confine_to_root=False（danger-full-access）时文件工具可以访问工作目录之外。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "outside.txt").write_text("out", encoding="utf-8")
    # 不限制路径的注册表
    registry = build_default_registry(workspace, confine_to_root=False)

    # 读工作目录之外的文件：之前会“路径越界”，现在可以读
    assert await registry.execute("read_file", json.dumps({"path": "../outside.txt"})) == (
        "     1\tout"
    )
    # 写工作目录之外的文件也可以
    await registry.execute(
        "write_file", json.dumps({"path": str(tmp_path / "new.txt"), "content": "x"})
    )
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "x"


async def test_invalid_arguments_are_reported(tmp_path: Path) -> None:
    """缺参数、JSON 语法错误、未知工具都转成 ToolError。"""
    registry = _registry(tmp_path)

    # 缺必填的 path 字段
    with pytest.raises(ToolError, match="参数不合法"):
        await registry.execute("read_file", json.dumps({}))
    # 参数不是合法 JSON
    with pytest.raises(ToolError, match="参数不合法"):
        await registry.execute("read_file", "{not json")
    # 工具名不存在
    with pytest.raises(ToolError, match="未知工具"):
        await registry.execute("nope", "{}")


async def test_run_command_returns_exit_code_and_output(tmp_path: Path) -> None:
    """run_command 返回退出码，并合并 stderr。"""
    # 不注入沙箱 provider 时，受约束模式会 fail-closed；这里直接测命令执行本身
    registry = build_default_registry(tmp_path, confine_to_root=False)

    ok = await registry.execute("run_command", json.dumps({"command": "echo hello"}))
    assert ok.startswith("退出码：0")
    assert "hello" in ok

    # 标准错误被合并进输出，非零退出码也要带回来
    bad = await registry.execute(
        "run_command",
        json.dumps({"command": _shell_command("echo oops 1>&2 & exit 3", "echo oops >&2; exit 3")}),
    )
    assert bad.startswith("退出码：3")
    assert "oops" in bad


async def test_run_command_timeout_kills_process(tmp_path: Path) -> None:
    """命令超时后会被终止，并在短时间内返回错误。"""
    registry = build_default_registry(tmp_path, command_timeout=0.2, confine_to_root=False)

    start = time.monotonic()
    with pytest.raises(ToolError, match="超时"):
        await registry.execute(
            "run_command",
            json.dumps({"command": _shell_command("ping -n 6 127.0.0.1 >nul", "sleep 5")}),
        )
    elapsed = time.monotonic() - start

    assert elapsed < 3  # 没有真的等 5 秒


async def test_run_command_timeout_seconds_arg_overrides_default(tmp_path: Path) -> None:
    """默认命令超时已放宽到 120 秒，单次调用可通过 timeout_seconds 覆盖。"""
    assert tools.COMMAND_TIMEOUT_SECONDS == 120.0
    registry = build_default_registry(tmp_path, confine_to_root=False)
    start = time.monotonic()
    with pytest.raises(ToolError, match=r"超时（0\.15 秒）"):
        await registry.execute(
            "run_command",
            json.dumps(
                {
                    "command": _shell_command("ping -n 6 127.0.0.1 >nul", "sleep 5"),
                    "timeout_seconds": 0.15,
                }
            ),
        )
    assert time.monotonic() - start < 3


def test_shell_argv_uses_platform_shell(monkeypatch: Any) -> None:
    """POSIX 用 bash -c，Windows 用 COMSPEC /d /s /c。"""
    monkeypatch.setattr(tools, "IS_WINDOWS", False)
    assert tools.shell_argv("echo hi") == ["bash", "-c", "echo hi"]

    monkeypatch.setattr(tools, "IS_WINDOWS", True)
    argv = tools.shell_argv("echo hi")
    assert argv[1:] == ["/d", "/s", "/c", "echo hi"]


def test_decode_windows_oem_fallback(monkeypatch: Any) -> None:
    """Windows 输出先按 UTF-8 解，失败再按 OEM 代码页回退，中文不乱码。"""
    monkeypatch.setattr(tools, "IS_WINDOWS", True)
    monkeypatch.setattr(tools, "_windows_oem_encoding", lambda: "cp936")
    assert tools._decode("你好".encode()) == "你好"
    assert tools._decode("你好".encode("cp936")) == "你好"


def test_truncate_output(monkeypatch: Any) -> None:
    """超过上限的输出会被截断并注明原始长度。"""
    monkeypatch.setattr(tools, "MAX_OUTPUT_CHARS", 5)  # 临时改小上限方便测试

    assert truncate_output("12345") == "12345"  # 没超长，不动
    truncated = truncate_output("123456789")
    assert truncated.startswith("12345")  # 保留前 5 个字符
    assert "原始长度 9" in truncated  # 附带原始长度提示


async def test_read_file_output_is_truncated(tmp_path: Path, monkeypatch: Any) -> None:
    """read_file 的返回值同样受输出上限约束。"""
    monkeypatch.setattr(tools, "READ_OUTPUT_CHARS", 5)
    (tmp_path / "big.txt").write_text("0123456789", encoding="utf-8")
    registry = _registry(tmp_path)

    result = await registry.execute("read_file", json.dumps({"path": "big.txt"}))

    assert result.startswith("     ")
    assert "已截断" in result


async def test_read_file_paginates_by_token_budget_for_cjk_lines(tmp_path: Path) -> None:
    """中文宽表未超字符上限但超出估算 token 上限时，read_file 也会自动分页。"""
    lines = [f"第{i}行|" + "通道配置说明表格内容" * 10 for i in range(1, 150)]
    (tmp_path / "wide.md").write_text("\n".join(lines), encoding="utf-8")
    registry = _registry(tmp_path)

    result = await registry.execute("read_file", json.dumps({"path": "wide.md", "limit": 150}))

    assert "继续读取请传 offset=" in result
    assert len(result) < tools.READ_OUTPUT_CHARS


async def test_write_outside_workspace_returns_sandbox_marker(tmp_path: Path) -> None:
    """越界写入返回统一 sandbox 标记与升权提示（各受约束模式一致）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    registry = _registry(workspace)
    with pytest.raises(
        ToolError, match=r"\[sandbox: file-write denied under workspace-write mode\].*路径越界"
    ):
        await registry.execute("write_file", json.dumps({"path": "../evil.txt", "content": "x"}))
    policy = SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=workspace)
    with pytest.raises(
        ToolError, match=r"\[sandbox: file-write denied under read-only mode\].*路径越界"
    ):
        await registry.execute(
            "write_file", json.dumps({"path": "../evil.txt", "content": "x"}), policy=policy
        )
    assert not (tmp_path / "evil.txt").exists()


async def test_read_file_ignores_additional_roots_in_read_only(tmp_path: Path) -> None:
    """只读模式下额外目录仍可读，但写入被拒绝。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "a.txt").write_text("x", encoding="utf-8")
    registry = _registry(workspace)
    read_only = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=workspace,
        additional_writable_roots=(extra,),
    )
    assert "x" in await registry.execute(
        "read_file", json.dumps({"path": str(extra / "a.txt")}), policy=read_only
    )
    with pytest.raises(ToolError, match="file-write denied under read-only mode"):
        await registry.execute(
            "write_file",
            json.dumps({"path": str(extra / "b.txt"), "content": "y"}),
            policy=read_only,
        )
    workspace_write = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=workspace,
        additional_writable_roots=(extra,),
    )
    assert "x" in await registry.execute(
        "read_file", json.dumps({"path": str(extra / "a.txt")}), policy=workspace_write
    )


async def test_registry_rejects_symlink_additional_root(tmp_path: Path) -> None:
    """通过注册表传入的符号链接额外根不能被 resolve() 洗成真目录。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    registry = build_default_registry(workspace, additional_roots=(link,))

    with pytest.raises(ToolError, match="符号链接"):
        await registry.execute(
            "write_file", json.dumps({"path": str(link / "a.txt"), "content": "x"})
        )
    assert not (real / "a.txt").exists()


def test_tool_descriptions_mention_sandbox_semantics(tmp_path: Path) -> None:
    """工具描述要同步普通写、读边界与网络范围。"""
    registry = _registry(tmp_path)
    descriptions = {s["function"]["name"]: s["function"]["description"] for s in registry.schemas()}
    assert "普通写不再询问" in descriptions["run_command"]
    assert "网络不在沙箱范围内" in descriptions["run_command"]
    assert "shell 读取不受沙箱限制" in descriptions["run_command"]
    assert "read_file 仍限制在工作区内" in descriptions["run_command"]
    assert "不再询问" in descriptions["write_file"]
    if os.name != "nt":
        assert "bwrap" in descriptions["run_command"]
        assert "Landlock" in descriptions["run_command"]


async def test_write_file_read_only_returns_sandbox_marker(tmp_path: Path) -> None:
    """read-only 下文件工具写入被拒，并带上统一标记和升权提示。"""
    registry = _registry(tmp_path)
    policy = SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path)

    with pytest.raises(ToolError, match="file-write denied under read-only mode"):
        await registry.execute(
            "write_file",
            json.dumps({"path": "a.txt", "content": "x"}),
            policy=policy,
        )
    assert not (tmp_path / "a.txt").exists()


async def test_run_command_without_provider_fails_closed(tmp_path: Path) -> None:
    """没有沙箱后端时，受约束模式的命令不能静默无隔离执行。"""
    registry = _registry(tmp_path)

    with pytest.raises(ToolError, match="sandbox: unavailable"):
        await registry.execute("run_command", json.dumps({"command": "echo hi"}))


async def test_additional_writable_root_is_allowed_for_write(tmp_path: Path) -> None:
    """workspace-write 下额外可写根内的 write_file 被放行。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    registry = _registry(workspace)
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=workspace,
        additional_writable_roots=(extra,),
    )

    await registry.execute(
        "write_file",
        json.dumps({"path": str(extra / "a.txt"), "content": "x"}),
        policy=policy,
    )
    assert (extra / "a.txt").read_text(encoding="utf-8") == "x"


def test_multi_edit_approval_shows_only_final_diff(tmp_path: Path) -> None:
    from xsgent.llm import ToolCall
    from xsgent.tui.formatting import write_file_change

    path = tmp_path / "a.txt"
    path.write_bytes(b"first\r\nlast\r\n")
    edits = [
        {"old_string": "first\r\nlast", "new_string": "middle"},
        {"old_string": "middle", "new_string": "final"},
    ]
    args = json.dumps({"path": path.name, "edits": edits})
    change = write_file_change(ToolCall("c1", "multi_edit", args), tmp_path)
    assert change and change.diff_lines == ("-first", "-last", "+final")
    assert path.read_bytes() == b"first\r\nlast\r\n"
    invalid = args.replace('"old_string": "middle"', '"old_string": "missing"')
    assert write_file_change(ToolCall("c2", "multi_edit", invalid), tmp_path) is None
