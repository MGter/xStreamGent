"""CLI 的单元测试：用假 LLM 跑完整的 CLI + Agent + 工具链路，不访问网络。"""

from __future__ import annotations

import copy  # 深拷贝请求消息
import json  # 构造工具参数
import os  # 调整会话文件修改时间，确保 --continue 选到预期的会话
import re  # 从输出里提取会话 id
from collections.abc import AsyncIterator  # 假 LLM 返回的事件流类型
from pathlib import Path  # 临时工作目录类型
from typing import Any, cast  # monkeypatch 等“任意类型”

import pytest  # 测试框架（autouse fixture）
from click.shell_completion import ShellComplete  # 测试 Click 的补全协议
from click.testing import CliRunner  # 在测试里模拟执行 Click 命令并抓取输出
from pydantic import SecretStr  # 构造测试配置

from xsgent import __version__, cli  # 被测模块；monkeypatch 会替换它里面的名字
from xsgent.agent.session import SessionStore  # 造几个会话供补全测试使用
from xsgent.app.zmodem import TransferResult  # 假的 sz 传输结果
from xsgent.config import (  # 配置异常与配置对象
    ConfigError,
    ModelOption,
    Settings,
    build_provider,
)
from xsgent.llm import (  # 流式事件与数据结构
    AssistantTurn,
    LLMError,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.status import StatusPhase, phase_label  # 活动阶段与状态行文案


def _settings() -> Settings:
    """造一份测试用配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


@pytest.fixture(autouse=True)
def _isolated_sessions(monkeypatch: Any, tmp_path: Path) -> None:
    """每个测试用独立的 XSGENT_HOME，运行数据写到临时目录，不碰真实用户目录。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    # CliRunner 的标准输入不是终端；审批相关测试默认模拟成可交互终端
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)


class FakeLLM:
    """按剧本依次返回预设事件序列的假 LLM，并记录每次收到的 messages。"""

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []  # 每次请求时的消息快照

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # 会话标题生成是一次内部调用：不占用剧本，也不计入对话请求记录
        first = messages[0] if messages else {}
        if (
            isinstance(first, dict)
            and first.get("role") == "system"
            and "session title" in str(first.get("content", ""))
        ):
            yield TextDelta("测试标题")
            yield TurnComplete(AssistantTurn(content="测试标题"))
            return
        self.requests.append(copy.deepcopy(messages))  # 记录请求内容
        for event in self._turns.pop(0):  # 取出并弹出这一轮的预设事件
            yield event

    async def aclose(self) -> None:
        """假客户端不需要释放资源。"""


def _final(*parts: str, usage: TokenUsage | None = None) -> list[StreamEvent]:
    """造一轮纯文本的最终回复（含多个流式片段）。"""
    text = "".join(parts)
    return [
        *[TextDelta(part) for part in parts],  # 每个片段一个文本事件
        TurnComplete(AssistantTurn(content=text), usage=usage),  # 最后是“本轮完成”
    ]


def _tool_turn(*calls: ToolCall) -> list[StreamEvent]:
    """造一轮只包含工具调用请求的回复。"""
    return [TurnComplete(AssistantTurn(content="", tool_calls=list(calls)))]


def _session_id(output: str) -> str:
    """从 CLI 输出里提取会话 id。"""
    match = re.search(r"会话：([A-Za-z0-9_-]+)", output)
    assert match is not None, output
    return match.group(1)


def test_streams_answer_to_stdout(monkeypatch: Any, tmp_path: Path) -> None:
    """正常路径：CLI 把流式片段打印出来，并正确组装用户问题。"""
    fake = FakeLLM([_final("hello ", "world")])

    # 替换配置加载和 LLM 类，避免读取真实配置、避免联网
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "用一句话", "介绍 TCP"])

    assert result.exit_code == 0, result.output  # 成功退出；失败时打印输出便于排查
    assert "hello world" in result.output  # 多个片段被连续打印
    assert "会话：" in result.output  # 单次执行也会创建会话并提示 id
    # 两个参数用空格拼成一句，并作为 user 消息发送
    assert fake.requests[0][-1] == {"role": "user", "content": "用一句话 介绍 TCP"}


def test_run_worktree_uses_separate_branch(monkeypatch: Any, tmp_path: Path) -> None:
    """-w/--worktree 新建独立分支与 worktree，会话工作目录落在 worktree 里。"""
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("需要 git")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_path),
    }
    for args in (["init", "-q", "-b", "main"],):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True, capture_output=True
    )
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")

    fake = FakeLLM([_final("好")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    result = CliRunner().invoke(cli.main, ["run", "-w", "demo", "--cwd", str(repo), "hi"])
    assert result.exit_code == 0, result.output
    worktree = repo / ".xsgent" / "worktrees" / "demo"
    assert (worktree / "a.txt").read_text(encoding="utf-8") == "dirty\n"
    assert "xsgent/demo" in result.output
    branches = subprocess.run(
        ["git", "branch", "--list", "xsgent/demo"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    ).stdout
    assert "xsgent/demo" in branches
    session_path = tmp_path / "xsgent-home" / "sessions" / f"{_session_id(result.output)}.jsonl"
    assert str(worktree) in session_path.read_text(encoding="utf-8")


def test_first_turn_generates_session_title(monkeypatch: Any, tmp_path: Path) -> None:
    """第一次成功回合后生成标题并写入会话日志。"""
    fake = FakeLLM([_final("你好")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "介绍一下自己"])

    assert result.exit_code == 0, result.output
    assert "会话标题：测试标题" in result.output
    session_id = _session_id(result.output)
    path = tmp_path / "xsgent-home" / "sessions" / f"{session_id}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    titles = [event for event in events if event["type"] == "session/title"]
    assert titles[-1]["title"] == "测试标题"


def test_approved_write_file(monkeypatch: Any, tmp_path: Path) -> None:
    """workspace-write 下工作区内写文件不再询问，直接成功。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "hi"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("已经写好。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "写文件"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hi"
    assert "允许执行 write_file？" not in result.output
    assert "工具调用  write_file" in result.output  # 展示了模型请求的工具调用
    assert "工具结果  已写入" in result.output  # 展示了工具结果预览
    assert "已经写好。" in result.output  # 最终回答被打印
    # 工具结果作为 tool 消息回传给了模型
    assert fake.requests[1][-1]["content"] == "已写入 a.txt（2 字符）"


def test_denied_write_file_is_not_executed(monkeypatch: Any, tmp_path: Path) -> None:
    """升权请求被用户拒绝：越界文件不会被写入，拒绝结果回传给模型。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../denied.txt",
                "content": "should not exist",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    fake = FakeLLM([_tool_turn(call), _final("好的，没有写入。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "写文件"], input="n\n")

    assert result.exit_code == 0, result.output
    assert not (tmp_path.parent / "denied.txt").exists()  # 没有执行写操作
    assert "拒绝" in fake.requests[1][-1]["content"]  # 模型收到了拒绝信息
    assert "好的，没有写入。" in result.output


def test_cwd_restricts_file_access(monkeypatch: Any, tmp_path: Path) -> None:
    """--cwd 之外的文件读不到：越界错误回传给模型，循环不崩溃。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")

    call = ToolCall(
        id="c1",
        name="read_file",
        arguments=json.dumps({"path": "../secret.txt"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("无法读取工作目录之外的路径。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(workspace), "读文件"])

    assert result.exit_code == 0, result.output
    tool_message = fake.requests[1][-1]
    assert "路径越界" in tool_message["content"]
    # 错误信息里只有被拒绝的路径，没有读到文件内容
    assert "只能访问工作目录" in tool_message["content"]
    assert "secret\n" not in tool_message["content"]


def test_config_error_is_reported(monkeypatch: Any) -> None:
    """配置错误：应该打印错误信息并以退出码 1 结束。"""

    def fail() -> Settings:
        # 模拟 load_settings 抛错
        raise ConfigError("未配置 API key")

    monkeypatch.setattr(cli, "load_settings", fail)  # 替换配置加载函数

    result = CliRunner().invoke(cli.main, ["run", "hi"])

    assert result.exit_code == 1
    assert "未配置 API key" in result.output


def test_llm_error_is_reported(monkeypatch: Any, tmp_path: Path) -> None:
    """模型请求失败：应该打印错误信息并以退出码 1 结束。"""

    class FailingLLM:
        """假的 LLM：请求一开始就抛 LLMError。"""

        def __init__(self, settings: Settings) -> None:
            pass  # 不需要保存配置

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            raise LLMError("API 请求失败（HTTP 500）：boom")  # 模拟请求失败
            yield TurnComplete(AssistantTurn(content=""))  # pragma: no cover

        async def aclose(self) -> None:
            """假客户端不需要释放资源。"""

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", FailingLLM)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "hi"])

    assert result.exit_code == 1
    assert "HTTP 500" in result.output


def test_keyboard_interrupt_exits_130(monkeypatch: Any) -> None:
    """Ctrl-C：应该提示已取消，并以 130 退出。"""

    async def interrupted(*args: Any, **kwargs: Any) -> None:
        # 模拟用户按 Ctrl-C 时抛出的 KeyboardInterrupt
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "_run_agent_turn", interrupted)  # 替换真正的任务函数

    result = CliRunner().invoke(cli.main, ["run", "hi"])

    assert result.exit_code == 130
    assert "已取消" in result.output


def test_read_only_denies_write_without_prompt(monkeypatch: Any, tmp_path: Path) -> None:
    """--permission read-only：写文件被直接拒绝，不弹审批提示。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "x"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("当前是只读模式。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(
        cli.main,
        ["run", "--cwd", str(tmp_path), "--permission", "read-only", "写文件"],
    )

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "a.txt").exists()
    assert "允许执行 write_file？" not in result.output  # 没有弹出审批提示
    tool_message = fake.requests[1][-1]
    assert "read-only" in tool_message["content"]
    assert "file-write denied under read-only mode" in tool_message["content"]


def test_danger_full_access_skips_approval_and_allows_outside_path(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """--permission danger-full-access：不问用户，且可以写到工作目录之外。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "../outside.txt", "content": "x"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("done")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    # 不提供任何输入：如果还会问审批，会因 EOF 被拒绝，文件不会写入
    result = CliRunner().invoke(
        cli.main,
        ["run", "--cwd", str(workspace), "--permission", "danger-full-access", "写文件"],
    )

    assert result.exit_code == 0, result.output
    assert (tmp_path / "outside.txt").read_text(encoding="utf-8") == "x"
    assert "权限  danger-full-access" in result.output  # 有明确的危险提示
    assert "允许执行 write_file？" not in result.output  # 没有弹出审批提示


def test_help_lists_permission_options() -> None:
    """组帮助列出子命令；run --help 里能看到权限选项和三个预设名。"""
    group_help = CliRunner().invoke(cli.main, ["--help"])
    assert group_help.exit_code == 0
    for name in ("chat", "run", "resume", "sessions"):
        assert name in group_help.output

    result = CliRunner().invoke(cli.main, ["run", "--help"])

    assert result.exit_code == 0
    assert "--permission" in result.output
    assert "--session" in result.output
    assert "--resume" in result.output
    assert "--continue" in result.output
    for name in ("read-only", "workspace-write", "danger-full-access"):
        assert name in result.output


def test_usage_is_printed(monkeypatch: Any, tmp_path: Path) -> None:
    """单次执行会打印本次和累计 Token 用量。"""
    usage = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    fake = FakeLLM([_final("hi", usage=usage)])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "hi"])

    assert result.exit_code == 0, result.output
    assert "  · 模型 test-model · 权限 workspace-write\n" in result.output
    assert "  · 用量  本次  输入 10 / 输出 5 / 合计 15\n" in result.output
    assert (" " * 10 + "累计  输入 10 / 输出 5 / 合计 15\n") in result.output


def test_run_command_in_workspace_sandbox_no_approval(monkeypatch: Any, tmp_path: Path) -> None:
    """workspace-write 下工作区内命令经沙箱执行，不再逐次询问。"""
    from xsgent.agent.sandbox_linux import LandlockProvider, probe_landlock

    abi = probe_landlock()
    if abi is None:
        pytest.skip("本机没有可用的 Landlock")
    monkeypatch.setattr(cli, "select_sandbox_provider", lambda: LandlockProvider(abi))
    call = ToolCall(
        id="c1",
        name="run_command",
        arguments=json.dumps({"command": "echo hi > inside.txt; cat inside.txt"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("写好了。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "写文件"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "inside.txt").read_text(encoding="utf-8") == "hi\n"
    assert "允许执行 run_command？" not in result.output
    tool_message = fake.requests[1][-1]
    assert tool_message["content"].startswith("退出码：0")
    assert "hi" in tool_message["content"]


def test_one_shot_session_can_be_resumed(monkeypatch: Any, tmp_path: Path) -> None:
    """单次执行打印会话 id；带上 --session 再执行能看到之前的问答。"""
    first_fake = FakeLLM([_final("第一次回答")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: first_fake)

    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "第一次问题"])
    assert first.exit_code == 0, first.output
    match = re.search(r"会话：([A-Za-z0-9_-]+)（用 xsgent resume", first.output)
    assert match is not None, first.output
    session_id = match.group(1)

    second_fake = FakeLLM([_final("第二次回答")])
    monkeypatch.setattr(cli, "LLM", lambda settings: second_fake)
    second = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--resume", session_id, "第二次问题"]
    )

    assert second.exit_code == 0, second.output
    assert "第二次回答" in second.output
    # 第二次请求的开头是 system，然后是恢复出来的第一轮问答，最后是本次问题
    sent = second_fake.requests[0]
    assert [message["role"] for message in sent] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert sent[1]["content"] == "第一次问题"
    assert sent[2]["content"] == "第一次回答"
    assert sent[3]["content"] == "第二次问题"


def test_missing_session_is_reported(monkeypatch: Any, tmp_path: Path) -> None:
    """--session 指向不存在的会话时，给出错误并以 1 退出。"""
    monkeypatch.setattr(cli, "load_settings", _settings)

    result = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--session", "no-such-session", "hi"]
    )

    assert result.exit_code == 1
    assert "会话不存在" in result.output


def test_chat_mode_multiple_turns(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent chat：连续两轮对话共用同一个会话，第二轮能看到第一轮。"""
    fake = FakeLLM([_final("pong"), _final("second")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["hi", "again", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "pong" in result.output
    assert "second" in result.output
    assert "会话：" in result.output
    # 第二轮请求包含第一轮的 user/assistant
    assert [message["role"] for message in fake.requests[1]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert fake.requests[1][1]["content"] == "hi"
    assert fake.requests[1][2]["content"] == "pong"
    assert fake.requests[1][3]["content"] == "again"


def test_chat_slash_commands(monkeypatch: Any, tmp_path: Path) -> None:
    """/tools 显示工具和当前权限下的处理方式，/session 显示会话信息。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    lines = iter(["/tools", "/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(
        cli.main, ["chat", "--cwd", str(tmp_path), "--permission", "read-only"]
    )

    assert result.exit_code == 0, result.output
    assert "read_file [允许]" in result.output
    assert "write_file [拒绝]" in result.output
    assert "run_command [允许]" in result.output
    assert "消息数：0" in result.output
    assert "恢复命令：xsgent resume" in result.output
    assert "当前权限模式：read-only" in result.output


def test_chat_download_command_sends_mentioned_file(monkeypatch: Any, tmp_path: Path) -> None:
    """/download：列出回答里提到的工作区文件，按序号经 sz 发送；目录先打成 zip。"""
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a.txt").write_text("hello", encoding="utf8")
    fake = FakeLLM([_final("写好了：`out/a.txt`，整个目录是 `out`")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    sent: list[tuple[str, bool]] = []

    def fake_send(path: Path, **_: Any) -> TransferResult:
        sent.append((path.name, path.is_file()))
        return TransferResult(True, "下载完成")

    monkeypatch.setattr(cli.zmodem, "send", fake_send)
    lines = iter(
        ["写个文件", "/download", "/download 1", "/download out", "/download ../x", "/exit"]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "1. out/a.txt（5 B）" in result.output and "2. out（目录，打成 zip）" in result.output
    assert sent == [("a.txt", True), ("out.zip", True)]
    assert "下载完成：out/a.txt" in result.output
    assert "无法下载：路径超出工作区" in result.output


def test_read_line_joins_backslash_continuations(monkeypatch: Any) -> None:
    """行模式：行尾单个反斜杠是续行，成对的反斜杠是内容本身。"""
    typed = iter(["第一行\\", "第二行 C:\\\\", "不会读到"])
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(typed)

    monkeypatch.setattr("builtins.input", fake_input)
    assert cli._read_line("me") == "第一行\n第二行 C:\\\\"
    assert prompts[1] == "… " and len(prompts) == 2


def test_chat_effort_and_providers_commands(monkeypatch: Any, tmp_path: Path) -> None:
    """/effort 记在会话里并带进下一次模型请求；/providers 列出来源；/model 认其他来源的模型。"""
    relay = build_provider(
        {
            "id": "relay",
            "name": "中转",
            "base_url": "https://relay.test/v1",
            "api_key": "k2",
            "models": ["big"],
        }
    )
    settings = _settings().model_copy(update={"providers": (relay,)})
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    seen: list[tuple[str, str | None]] = []
    fake = FakeLLM([_final("pong")])

    def make(turn_settings: Settings) -> FakeLLM:
        seen.append((turn_settings.model, turn_settings.reasoning_effort))
        return fake

    monkeypatch.setattr(cli, "LLM", make)
    lines = iter(
        [
            "/effort",
            "/effort high",
            "/effort bogus",
            "/model big",
            "hi",
            "/providers",
            "/model",
            "/exit",
        ]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "思考强度：auto" in result.output and "思考强度已设为 high" in result.output
    assert "思考强度只能是" in result.output
    assert seen[0] == ("中转/big", "high")  # 裸模型名补上了来源名称前缀，档位带进了请求
    assert "relay · OpenAI Chat Completions · https://relay.test/v1 · 有密钥" in result.output
    assert "中转/big · 中转（当前）" in result.output


def test_chat_clear_starts_new_session(monkeypatch: Any, tmp_path: Path) -> None:
    """/clear 创建新的会话 id，旧会话文件仍保留。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    lines = iter(["/session", "/clear", "/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "已开始新会话" in result.output
    ids = re.findall(r"会话：([A-Za-z0-9_-]+)", result.output)
    assert len(set(ids)) >= 2  # 至少出现了两个不同的会话 id


def test_chat_prompt_command_alias_expands_to_question(monkeypatch: Any, tmp_path: Path) -> None:
    """提示词命令（含别名 /code-review）展开成提问发给模型，不把命令字面量当聊天。"""
    fake = FakeLLM([_final("审查完成")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["/code-review src", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "审查完成" in result.output
    assert len(fake.requests) == 1
    content = fake.requests[0][-1]["content"]
    assert isinstance(content, str)
    assert "审查" in content and "src" in content
    assert not content.startswith("/code-review")


def test_chat_recovers_from_llm_error(monkeypatch: Any, tmp_path: Path) -> None:
    """chat 里一次请求失败只打印错误，不退出聊天循环。"""
    fake = FakeLLM([_final("after-error")])
    calls = {"count": 0}

    def make_llm(settings: Settings) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:

            class Failing:
                async def stream_turn(
                    self, messages: list[Any], tools: list[Any] | None = None
                ) -> AsyncIterator[StreamEvent]:
                    raise LLMError("API 请求失败（HTTP 500）：boom")
                    yield TurnComplete(AssistantTurn(content=""))  # pragma: no cover

                async def aclose(self) -> None:
                    pass

            return Failing()
        return fake

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", make_llm)
    lines = iter(["hi", "again", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "HTTP 500" in result.output
    assert "after-error" in result.output


def test_chat_resumes_existing_session(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent --session <id> chat：恢复单次任务留下的会话，提问能带上旧历史。"""
    first_fake = FakeLLM([_final("第一次回答")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: first_fake)
    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "第一次问题"])
    assert first.exit_code == 0, first.output
    match = re.search(r"会话：([A-Za-z0-9_-]+)（用 xsgent resume", first.output)
    assert match is not None, first.output
    session_id = match.group(1)

    fake = FakeLLM([_final("继续回答")])
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["接着问", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["resume", "--cwd", str(tmp_path), session_id])

    assert result.exit_code == 0, result.output
    assert "已恢复会话" in result.output
    assert "继续回答" in result.output
    sent = fake.requests[0]
    assert [message["role"] for message in sent] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert sent[2]["content"] == "第一次回答"
    assert sent[3]["content"] == "接着问"


def test_sessions_lists_sessions(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent sessions 列出会话 id、消息数和工作目录。"""
    fake = FakeLLM([_final("one"), _final("two")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "q1"])
    second = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "q2"])
    ids = [_session_id(result.output) for result in (first, second) if result.exit_code == 0]
    assert len(ids) == 2, (first.output, second.output)

    # 当前工作区不在临时目录时，默认隐藏 /tmp 下的会话
    monkeypatch.setattr(cli, "is_temp_workspace", lambda _cwd: False)
    hidden = CliRunner().invoke(cli.main, ["sessions"])
    assert hidden.exit_code == 0, hidden.output
    assert "还没有会话" in hidden.output

    # 当前工作区本身在临时目录时不隐藏
    monkeypatch.setattr(cli, "is_temp_workspace", lambda _cwd: True)
    result = CliRunner().invoke(cli.main, ["sessions"])

    assert result.exit_code == 0, result.output
    for session_id in ids:
        assert session_id in result.output
    assert "2 条消息" in result.output
    assert str(tmp_path) in result.output
    assert "测试标题" in result.output
    assert "创建 " in result.output and "更新 " in result.output
    assert "用量 输入 " in result.output and "合计 " in result.output


def test_sessions_without_sessions(monkeypatch: Any) -> None:
    """没有任何会话时，xsgent sessions 给出明确提示而不是报错。"""
    result = CliRunner().invoke(cli.main, ["sessions"])

    assert result.exit_code == 0, result.output
    assert "还没有会话" in result.output


def test_chat_continue_uses_latest_session_in_cwd(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent chat -c 恢复当前工作目录最近使用的会话，不受其他目录会话影响。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    fake = FakeLLM([_final("one"), _final("two"), _final("other")])
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "q1"])
    second = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "q2"])
    first_id = _session_id(first.output)
    second_id = _session_id(second.output)
    # 把第一个会话的文件时间调旧，保证“最近使用”确定是第二个（不依赖时钟粒度）
    sessions_dir = tmp_path / "xsgent-home" / "sessions"
    os.utime(sessions_dir / f"{first_id}.jsonl", (1_000_000, 1_000_000))

    other = tmp_path / "other"
    other.mkdir()
    CliRunner().invoke(cli.main, ["run", "--cwd", str(other), "other question"])

    lines = iter(["/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path), "-c"])

    assert result.exit_code == 0, result.output
    assert f"已恢复会话：{second_id}" in result.output


def test_continue_without_sessions_is_reported(monkeypatch: Any, tmp_path: Path) -> None:
    """工作目录下没有会话时，-c 给出错误并以 1 退出。"""
    monkeypatch.setattr(cli, "load_settings", _settings)

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path), "-c"])

    assert result.exit_code == 1
    assert "没有可恢复的会话" in result.output


def test_session_selectors_are_mutually_exclusive(monkeypatch: Any, tmp_path: Path) -> None:
    """--session / --resume / --continue 同时给多个时报用法错误。"""
    monkeypatch.setattr(cli, "load_settings", _settings)

    both_ids = CliRunner().invoke(
        cli.main, ["chat", "--cwd", str(tmp_path), "--session", "a", "--resume", "b"]
    )
    assert both_ids.exit_code == 2
    assert "只能选一个" in both_ids.output

    with_continue = CliRunner().invoke(
        cli.main, ["chat", "--cwd", str(tmp_path), "--session", "a", "-c"]
    )
    assert with_continue.exit_code == 2
    assert "不能和" in with_continue.output


def test_run_continue_uses_latest_session(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent run -c "问题" 在最近会话里续问一次。"""
    first_fake = FakeLLM([_final("第一次回答")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: first_fake)
    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "第一次问题"])
    assert first.exit_code == 0, first.output

    second_fake = FakeLLM([_final("第二次回答")])
    monkeypatch.setattr(cli, "LLM", lambda settings: second_fake)
    second = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "-c", "第二次问题"])

    assert second.exit_code == 0, second.output
    assert "已恢复会话" in second.output
    assert "第二次回答" in second.output
    sent = second_fake.requests[0]
    assert [message["role"] for message in sent] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert sent[1]["content"] == "第一次问题"
    assert sent[3]["content"] == "第二次问题"


def test_input_history_path_uses_xsgent_home(monkeypatch: Any, tmp_path: Path) -> None:
    """输入历史放在 $XSGENT_HOME/history；非终端环境中不启用。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    expected = tmp_path / "xsgent-home" / "history"
    assert cli._input_history_path() == expected
    assert cli._load_input_history() is None


def test_input_prompt_is_plain_text() -> None:
    """交互提示符不带 ANSI 转义，避免被终端/readline 原样显示出来。"""
    assert cli._input_prompt("user") == "user › "
    assert "\033" not in cli._input_prompt("user")


def test_completion_lists_session_ids(tmp_path: Path) -> None:
    """resume 参数及 --session / --resume 选项能按前缀补全会话 id。"""
    store = SessionStore()
    first = store.create(tmp_path)
    second = store.create(tmp_path)
    completion = ShellComplete(cli.main, {}, "xsgent", "_XSGENT_COMPLETE")

    values = {item.value for item in completion.get_completions(["resume"], "")}
    assert {first.id, second.id} <= values
    narrowed = {item.value for item in completion.get_completions(["resume"], first.id[:-1])}
    assert narrowed == {first.id}

    for option in ("--session", "--resume"):
        values = {
            item.value for item in completion.get_completions(["chat", option], second.id[:-1])
        }
        assert values == {second.id}


def test_readline_tracks_workspace_skills(tmp_path: Path) -> None:
    root = tmp_path
    skill = root / ".xsgent/skills/grill-me/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: grill-me\n---\n正文", encoding="utf-8")
    complete = cli._make_slash_completer(
        _FakeReadline("/gr"), context_provider=lambda: cli.commands.CompletionContext(root=root)
    )
    assert complete("/gr", 0) == "/grill-me "
    root = tmp_path / "other"
    assert complete("/gr", 0) is None


def test_slash_candidates() -> None:
    """斜杠命令补全只给出当前词位置上的候选。"""
    assert cli._slash_candidates("/perm") == ["/permission"]
    permission = cli._slash_candidates("/permission ")
    assert set(permission) == {
        "forget",
        *cli.PRESETS,
        "strict-on",
        "strict-off",
        "network-allow",
        "network-deny",
    }
    assert cli._slash_candidates("/permission re") == ["read-only"]
    assert cli._slash_candidates("/permission readonly") == []
    assert cli._slash_candidates("/name ") == ["user", "agent"]
    assert cli._slash_candidates("/name u") == ["user"]
    assert cli._slash_candidates("/name user ") == []
    assert cli._slash_candidates("/tool") == ["/tools"]
    assert cli._slash_candidates("hello") == []


class _FakeReadline:
    """只提供补全器需要的 get_line_buffer。"""

    def __init__(self, line: str) -> None:
        self.line = line

    def get_line_buffer(self) -> str:
        return self.line


def test_slash_completer_returns_matches_and_then_none() -> None:
    """readline 依次用 state=0,1,... 取候选，取完后返回 None。"""
    complete = cli._make_slash_completer(_FakeReadline("/permission r"))  # type: ignore[arg-type]
    assert complete("", 0) == "read-only"
    assert complete("", 1) is None


def test_permission_is_persisted_across_resume(monkeypatch: Any, tmp_path: Path) -> None:
    """--permission read-only 写入会话；之后不带 --permission 恢复仍保持只读。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    first_fake = FakeLLM([_final("只读会话")])
    monkeypatch.setattr(cli, "LLM", lambda settings: first_fake)
    first = CliRunner().invoke(
        cli.main,
        ["run", "--cwd", str(tmp_path), "--permission", "read-only", "第一次"],
    )
    assert first.exit_code == 0, first.output
    session_id = _session_id(first.output)

    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "x"}),
    )
    second_fake = FakeLLM([_tool_turn(call), _final("没有权限写入。")])
    monkeypatch.setattr(cli, "LLM", lambda settings: second_fake)
    second = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--session", session_id, "写文件"]
    )

    assert second.exit_code == 0, second.output
    assert not (tmp_path / "a.txt").exists()
    assert "允许执行 write_file？" not in second.output
    tool_message = second_fake.requests[1][-1]
    assert "read-only" in tool_message["content"]
    assert "file-write denied under read-only mode" in tool_message["content"]


def test_explicit_permission_overrides_resumed_session(monkeypatch: Any, tmp_path: Path) -> None:
    """恢复会话时显式 --permission 覆盖已保存状态并写新事件。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    first_fake = FakeLLM([_final("只读会话")])
    monkeypatch.setattr(cli, "LLM", lambda settings: first_fake)
    first = CliRunner().invoke(
        cli.main,
        ["run", "--cwd", str(tmp_path), "--permission", "read-only", "第一次"],
    )
    assert first.exit_code == 0, first.output
    session_id = _session_id(first.output)

    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "b.txt", "content": "ok"}),
    )
    second_fake = FakeLLM([_tool_turn(call), _final("写好了。")])
    monkeypatch.setattr(cli, "LLM", lambda settings: second_fake)
    second = CliRunner().invoke(
        cli.main,
        [
            "run",
            "--cwd",
            str(tmp_path),
            "--session",
            session_id,
            "--permission",
            "workspace-write",
            "写文件",
        ],
    )

    assert second.exit_code == 0, second.output
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "ok"
    assert "允许执行 write_file？" not in second.output


def test_approval_events_are_persisted(monkeypatch: Any, tmp_path: Path) -> None:
    """终端批准后会写 approval/asked + approval/decided 审计事件。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../a.txt",
                "content": "hi",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    fake = FakeLLM([_tool_turn(call), _final("已经写好。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "写文件"], input="y\n")
    assert result.exit_code == 0, result.output
    session_id = _session_id(result.output)
    path = tmp_path / "xsgent-home" / "sessions" / f"{session_id}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    asked = [event for event in events if event["type"] == "approval/asked"]
    decided = [event for event in events if event["type"] == "approval/decided"]
    assert len(asked) == len(decided) == 1
    assert asked[0]["request_id"] == decided[0]["request_id"]
    assert asked[0]["tool"] == "write_file"
    assert asked[0]["requested_mode"] == "danger-full-access"
    assert asked[0]["reason"] == "需要写到工作区外"
    assert decided[0]["outcome"] == "allowed-once"
    assert (tmp_path.parent / "a.txt").read_text(encoding="utf-8") == "hi"


def test_permission_command_shows_and_switches(monkeypatch: Any, tmp_path: Path) -> None:
    """chat 里 /permission 查看和切换预设，/session 显示切换后的状态。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    lines = iter(
        [
            "/permission",
            "/permission read-only",
            "/permission",
            "/session",
            "/exit",
        ]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "当前权限预设：workspace-write" in result.output
    assert "权限已切换为：read-only" in result.output
    assert "沙箱模式：read-only；审批策略：ask" in result.output
    assert "当前权限模式：read-only" in result.output
    assert "沙箱只管写" in result.output
    assert "网络不在沙箱范围内" in result.output


def test_permission_auto_requires_auto_review_enabled(monkeypatch: Any, tmp_path: Path) -> None:
    """默认关闭 auto_review 时，--permission auto 与 /permission auto 都提示先启用。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    result = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--permission", "auto", "你好"]
    )
    assert result.exit_code != 0
    assert "auto_review" in result.output

    lines = iter(["/permission auto", "/permission", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    chat = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])
    assert chat.exit_code == 0, chat.output
    assert "需要先在配置文件启用 [auto_review]" in chat.output
    assert "当前权限预设：workspace-write" in chat.output


def test_permission_auto_switches_when_enabled(monkeypatch: Any, tmp_path: Path) -> None:
    """启用 [auto_review] 后可以切到自动评审预设，并给出实验性提示。"""
    from xsgent.config import AutoReviewConfig

    enabled = _settings().model_copy(update={"auto_review": AutoReviewConfig(enabled=True)})
    monkeypatch.setattr(cli, "load_settings", lambda: enabled)
    lines = iter(["/permission auto", "/permission", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "权限已切换为：auto" in result.output
    assert "实验性 auto 预设" in result.output
    assert "当前权限预设：auto" in result.output


def test_resumed_session_different_cwd_reports_workspace_change(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """恢复会话时 --cwd 与 meta.cwd 不同：提示权限边界按当前目录计算。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    first_dir = tmp_path / "a"
    second_dir = tmp_path / "b"
    first_dir.mkdir()
    second_dir.mkdir()
    monkeypatch.setattr(cli, "LLM", lambda settings: FakeLLM([_final("第一次")]))
    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(first_dir), "第一次"])
    assert first.exit_code == 0, first.output
    session_id = _session_id(first.output)
    monkeypatch.setattr(cli, "LLM", lambda settings: FakeLLM([_final("第二次")]))
    second = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(second_dir), "--session", session_id, "第二次"]
    )
    assert second.exit_code == 0, second.output
    assert "权限边界按当前 --cwd 计算" in second.output


def test_chat_clear_inherits_permission(monkeypatch: Any, tmp_path: Path) -> None:
    """/clear 创建的新会话继承当前权限状态。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    lines = iter(["/permission read-only", "/clear", "/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "已开始新会话" in result.output
    assert "当前权限模式：read-only" in result.output


def test_permission_switch_applies_to_next_turn(monkeypatch: Any, tmp_path: Path) -> None:
    """chat 中切换到只读后，下一次工具调用立刻按只读状态处理。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "x"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("只读，不能写。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["/permission read-only", "写文件", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "a.txt").exists()
    assert "允许执行 write_file？" not in result.output
    assert "file-write denied under read-only mode" in fake.requests[1][-1]["content"]


def test_non_interactive_stdin_has_no_approval_channel(monkeypatch: Any, tmp_path: Path) -> None:
    """非交互 stdin 不注册终端应答者，审批请求 fail-closed 为 unavailable。"""
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: False)
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../unavailable.txt",
                "content": "x",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    fake = FakeLLM([_tool_turn(call), _final("没有审批通道。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "写文件"])

    assert result.exit_code == 0, result.output
    assert not (tmp_path.parent / "unavailable.txt").exists()
    assert "允许执行 write_file？" not in result.output
    assert "unavailable" in fake.requests[1][-1]["content"]


def test_cli_name_options_show_in_output_and_system_prompt(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """--agent-name / --user-name 反映到标签、输入回显和系统提示词。"""
    fake = FakeLLM([_final("你好")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(
        cli.main,
        [
            "run",
            "--cwd",
            str(tmp_path),
            "--agent-name",
            "xSgent",
            "--user-name",
            "用户A",
            "打个招呼",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "用户A › 打个招呼" in result.output
    assert "● xSgent" in result.output
    system_prompt = fake.requests[0][0]["content"]
    assert "You are xSgent" in system_prompt
    assert "用户A" in system_prompt


def test_config_names_are_applied_to_new_session(monkeypatch: Any, tmp_path: Path) -> None:
    """新会话使用配置文件里的 agent_name / user_name。"""
    settings = _settings().model_copy(update={"agent_name": "配置助手", "user_name": "配置用户"})
    fake = FakeLLM([_final("好的")])
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "LLM", lambda _settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "你好"])

    assert result.exit_code == 0, result.output
    assert "配置用户 › 你好" in result.output
    assert "● 配置助手" in result.output


def test_chat_name_command_updates_prompt_and_session(monkeypatch: Any, tmp_path: Path) -> None:
    """/name 切换双方名称，后续输入提示符使用新名称，事件写入会话日志。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    names_seen: list[str] = []
    lines = iter(
        [
            "/name user 用户A",
            "/name agent 助手B",
            "/name",
            "/session",
            "/exit",
        ]
    )

    def fake_read_line(user_name: str) -> str:
        names_seen.append(user_name)
        return next(lines)

    monkeypatch.setattr(cli, "_read_line", fake_read_line)
    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert names_seen[0] == "user"
    assert names_seen[1] == "用户A"
    assert "名称已更新：用户 用户A；助手 助手B" in result.output
    assert "用户名称：用户A；助手名称：助手B" in result.output

    session_id = _session_id(result.output)
    path = tmp_path / "xsgent-home" / "sessions" / f"{session_id}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert any(event["type"] == "identity/user" and event["name"] == "用户A" for event in events)
    assert any(event["type"] == "identity/agent" and event["name"] == "助手B" for event in events)


def test_chat_name_command_saves_only_that_name_globally(monkeypatch: Any, tmp_path: Path) -> None:
    """/name 存为全局默认；会话名没变也保存，且不带上命令行临时指定的助手名。"""
    from xsgent import persona

    monkeypatch.setattr(cli, "load_settings", _settings)
    lines = iter(["/name user MGter", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))
    args = ["chat", "--cwd", str(tmp_path), "--user-name", "MGter", "--agent-name", "临时"]
    result = CliRunner().invoke(cli.main, args)

    assert result.exit_code == 0, result.output
    assert "名称未变化" in result.output
    assert "已保存为全局默认" in result.output
    assert persona.load_identity() == {"user_name": "MGter"}


def test_no_status_flag_controls_elapsed_footnote(monkeypatch: Any, tmp_path: Path) -> None:
    """--no-status 关闭耗时脚注；启用状态时正常完成的回合带耗时行。"""
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "_status_enabled", lambda console, no_status: not no_status)

    fake = FakeLLM([_final("你好")])
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    enabled = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "你好"])
    assert enabled.exit_code == 0, enabled.output
    assert "  · 耗时  " in enabled.output

    fake_disabled = FakeLLM([_final("你好")])
    monkeypatch.setattr(cli, "LLM", lambda settings: fake_disabled)
    disabled = CliRunner().invoke(cli.main, ["run", "--no-status", "--cwd", str(tmp_path), "你好"])
    assert disabled.exit_code == 0, disabled.output
    assert "耗时" not in disabled.output


def _picker_settings() -> Settings:
    """带三个模型选择器选项的测试配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="base-model",
        model_picker=(
            ModelOption(model="m1", label="模型一", description="快"),
            ModelOption(model="m2", label="模型二", description="强"),
        ),
    )


def test_chat_startup_banner_and_idle_footer(monkeypatch: Any, tmp_path: Path) -> None:
    """chat 启动打印紧凑横幅；启用状态时提示行常驻模型、权限与快捷键。"""
    settings = _picker_settings()
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "_status_enabled", lambda console, no_status: True)
    monkeypatch.setattr(cli, "_read_line", lambda _name: "/exit")

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert f"▌ xSgent v{__version__}" in result.output
    assert "· 模型 base-model" in result.output
    assert "· 权限 workspace-write" in result.output
    assert f"· 目录 {tmp_path.resolve()}" in result.output
    assert "会话：" in result.output
    assert "· 模型 base-model · 权限 workspace-write" in result.output
    assert "/model 模型 · /permission 权限 · /help 命令" in result.output


def test_startup_banner_uses_model_picker_label(monkeypatch: Any, tmp_path: Path) -> None:
    """启动横幅和权限警告共用紧凑输出；选择器标签与模型 id 同时展示。"""
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="group/swam[1m]",
        model_picker=(
            ModelOption(
                model="group/swam[1m]",
                label="swarm · routing group",
                description="via magpie",
            ),
        ),
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "_read_line", lambda _name: "/exit")

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "swarm · routing group（group/swam[1m]）" in result.output


def test_model_slash_picker_lists_and_resolves_choice(monkeypatch: Any, tmp_path: Path) -> None:
    """/model 列出带说明的选择器；支持序号、标签、模型名与 default 清除。"""
    settings = _picker_settings()
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    lines = iter(
        ["/model", "/model 2", "/session", "/model 模型一", "/model 99", "/model default", "/exit"]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    output = result.output
    assert "当前模型：base-model（来源：全局默认；全局默认：base-model）" in output
    assert "可选模型（/model <序号|模型名|标签> 切换" in output
    assert "  1. 模型一 [m1] — 快" in output
    assert "  2. 模型二 [m2] — 强" in output
    assert "会话模型已切换为：m2（模型二）" in output
    assert "模型：m2（会话指定；全局默认：base-model）" in output
    assert "会话模型已切换为：m1（模型一）" in output
    assert "模型序号超出范围：99（可选 1-2）" in output
    assert "会话模型已切换为：base-model（全局默认：base-model）" in output


def test_model_completion_includes_picker_models() -> None:
    """/model 参数补全包含 default 与配置的模型 id。"""
    settings = _picker_settings()
    assert cli._slash_candidates("/model ") == ["default"]
    assert cli._slash_candidates("/model ", settings) == ["default", "m1", "m2"]
    assert cli._slash_candidates("/model m", settings) == ["m1", "m2"]
    assert cli._slash_candidates("/model d", settings) == ["default"]


# ---------- H5：无头模式 ----------


def test_run_json_output_only_json_on_stdout(monkeypatch: Any, tmp_path: Path) -> None:
    fake = FakeLLM([_final("答案", usage=TokenUsage(3, 2, 5))])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--output-format", "json", "问题"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)  # stdout 只有一个 JSON 对象
    assert payload["result"] == "答案"
    assert payload["is_error"] is False and payload["error"] is None
    assert payload["usage"] == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    assert payload["session_id"]
    assert "答案" in result.stderr  # 过程输出仍在 stderr


def test_run_json_reports_error_with_exit_code_1(monkeypatch: Any, tmp_path: Path) -> None:
    class Broken:
        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            if messages is not None:
                raise LLMError("API 请求失败（HTTP 500）：boom")
            yield TextDelta("")  # pragma: no cover

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: Broken())
    result = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "--output-format", "json", "问题"]
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["is_error"] is True and "HTTP 500" in payload["error"]


def test_run_reads_prompt_from_stdin(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "load_settings", _settings)
    fake = FakeLLM([_final("a"), _final("b")])
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    # 没有参数：整个 stdin 就是问题
    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path)], input="解释这段日志\n")
    assert result.exit_code == 0, result.output
    assert fake.requests[0][-1]["content"] == "解释这段日志"

    # 参数 + "-"：参数是指令，stdin 是材料
    result = CliRunner().invoke(
        cli.main, ["run", "--cwd", str(tmp_path), "总结一下", "-"], input="ERROR x\nERROR y\n"
    )
    assert result.exit_code == 0, result.output
    assert fake.requests[1][-1]["content"] == "总结一下\n\nERROR x\nERROR y"


def test_run_empty_prompt_is_usage_error(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "load_settings", _settings)
    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path)], input="")
    assert result.exit_code == 2


def test_prompt_command_shows_current_system_prompt(monkeypatch: Any, tmp_path: Path) -> None:
    """/prompt：首行是摘要，后面是与 Agent 实际发送一致的系统提示词全文。"""
    from xsgent.agent.session import SessionStore

    session = SessionStore().create(tmp_path)
    preview = cli.system_prompt_preview(_settings(), session, tmp_path, None, None)
    summary, _, body = preview.partition("\n")
    assert summary.startswith("系统提示词（") and "tokens" in summary
    assert body.startswith("You are xSgent")
    assert "# Environment" in body and "# Permissions" in body


def test_skill_slash_command_and_reasoning_folder(tmp_path: Path) -> None:
    question = cli.skill_command("/ffmpeg", "把 a.mp4 转成 720p", tmp_path)
    assert question is not None and "[使用 skill：ffmpeg]" in question
    assert question.endswith("任务：把 a.mp4 转成 720p")
    assert cli.skill_command("/nope", "", tmp_path) is None

    infos: list[str] = []
    texts: list[str] = []
    statuses: list[tuple[StatusPhase, str]] = []

    class Printer:
        def info(self, message: str, **kwargs: Any) -> None:
            infos.append(message)

        def text(self, chunk: str) -> None:
            texts.append(chunk)

        def status(self, phase: StatusPhase, detail: str = "") -> None:
            statuses.append((phase, detail))

    folder = cli._ReasoningFolder(cast(Any, Printer()))  # pyright: ignore[reportPrivateUsage]
    on_text = folder.wrap(Printer().text)
    folder.add("先想")
    folder.add("一下\n")
    folder.add("再看文件")
    on_text("答")
    on_text("案")
    # 思考中状态行实时显示最新一行；折叠后的摘要带上最后一行
    assert statuses == [
        (StatusPhase.THINKING, "先想"),
        (StatusPhase.THINKING, "先想一下"),
        (StatusPhase.THINKING, "再看文件"),
    ]
    assert infos == ["💭 思考过程（9 字）· 再看文件\n先想一下\n再看文件"]
    assert texts == ["答", "案"]
    assert phase_label(StatusPhase.THINKING, "再看文件") == "思考中 · 💭 再看文件"


async def test_turn_takes_lease_and_syncs_external_changes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回合开始前占住会话并同步别处写入的内容；别处正在跑回合时拒绝，不两处同时写。"""
    from xsgent.agent.session import SessionBusyError

    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    store.load(session.id).append_message({"role": "user", "content": "别处的提问"})
    seen: list[list[Any]] = []
    infos: list[str] = []

    async def fake_unlocked(settings: Any, question: str, registry: Any, s: Any, *a: Any, **k: Any):
        seen.append([m.get("content") for m in s.messages])
        with pytest.raises(SessionBusyError):  # 回合进行中，别处拿不到租约
            store.acquire_lease(store.load(s.id))
        return "ok"

    class Printer:
        def info(self, message: str, **kwargs: Any) -> None:
            infos.append(message)

    monkeypatch.setattr(cli, "_run_agent_turn_unlocked", fake_unlocked)
    result = await cli._run_agent_turn(
        _settings(), "q", cast(Any, None), session, cast(Any, Printer())
    )
    assert result == "ok" and seen == [["别处的提问"]]
    assert infos and "别处有更新" in infos[0] and "追加了 1 条消息" in infos[0]

    lease = store.acquire_lease(store.load(session.id))  # 别处正在跑
    try:
        with pytest.raises(SessionBusyError):
            await cli._run_agent_turn(
                _settings(), "q", cast(Any, None), session, cast(Any, Printer())
            )
    finally:
        lease.release()


def test_version_reports_current_package_without_model_configuration() -> None:
    result = CliRunner().invoke(cli.main, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"xsgent, version {__version__}"


async def test_cli_turn_preserves_budget_and_max_turns(tmp_path, monkeypatch):
    """CLI run --max-budget-usd must reach the actual unlocked turn, not TypeError."""
    seen: dict[str, Any] = {}

    async def unlocked(*args: Any, **kwargs: Any):
        seen.update(kwargs)
        return "synthetic"

    monkeypatch.setattr(cli.turns, "run_agent_turn_unlocked", unlocked)
    session = SessionStore(tmp_path).create(tmp_path)
    assert await cli._run_agent_turn(
        _settings(), "synthetic", cast(Any, None), session, cast(Any, None),
        max_turns_override=7, max_budget_usd=0.5,
    ) == "synthetic"
    assert seen["max_turns_override"] == 7
    assert seen["max_budget_usd"] == 0.5
