"""CLI 的单元测试：用假 LLM 跑完整的 CLI + Agent + 工具链路，不访问网络。"""

from __future__ import annotations

import copy  # 深拷贝请求消息
import json  # 构造工具参数
from collections.abc import AsyncIterator  # 假 LLM 返回的事件流类型
from pathlib import Path  # 临时工作目录类型
from typing import Any  # monkeypatch 等“任意类型”

from click.testing import CliRunner  # 在测试里模拟执行 Click 命令并抓取输出
from pydantic import SecretStr  # 构造测试配置

from gent import cli  # 被测模块；monkeypatch 会替换它里面的名字
from gent.config import ConfigError, Settings  # 配置异常与配置对象
from gent.llm import (  # 流式事件与数据结构
    AssistantTurn,
    LLMError,
    StreamEvent,
    TextDelta,
    ToolCall,
    TurnComplete,
)


def _settings() -> Settings:
    """造一份测试用配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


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
        self.requests.append(copy.deepcopy(messages))  # 记录请求内容
        for event in self._turns.pop(0):  # 取出并弹出这一轮的预设事件
            yield event


def _final(*parts: str) -> list[StreamEvent]:
    """造一轮纯文本的最终回复（含多个流式片段）。"""
    text = "".join(parts)
    return [
        *[TextDelta(part) for part in parts],  # 每个片段一个文本事件
        TurnComplete(AssistantTurn(content=text)),  # 最后是“本轮完成”
    ]


def _tool_turn(*calls: ToolCall) -> list[StreamEvent]:
    """造一轮只包含工具调用请求的回复。"""
    return [TurnComplete(AssistantTurn(content="", tool_calls=list(calls)))]


def test_streams_answer_to_stdout(monkeypatch: Any, tmp_path: Path) -> None:
    """正常路径：CLI 把流式片段打印出来，并正确组装用户问题。"""
    fake = FakeLLM([_final("hello ", "world")])

    # 替换配置加载和 LLM 类，避免读取真实配置、避免联网
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(
        cli.main, ["--cwd", str(tmp_path), "用一句话", "介绍 TCP"]
    )

    assert result.exit_code == 0, result.output  # 成功退出；失败时打印输出便于排查
    assert "hello world" in result.output  # 多个片段被连续打印
    # 两个参数用空格拼成一句，并作为 user 消息发送
    assert fake.requests[0][-1] == {"role": "user", "content": "用一句话 介绍 TCP"}


def test_approved_write_file(monkeypatch: Any, tmp_path: Path) -> None:
    """模型调用 write_file 且用户输入 y：文件被写入，循环继续到最终回答。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "hi"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("已经写好。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    # input="y\n" 模拟用户在审批提示里敲 y 回车
    result = CliRunner().invoke(cli.main, ["--cwd", str(tmp_path), "写文件"], input="y\n")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hi"
    assert "[工具调用]" in result.output  # 展示了模型请求的工具调用
    assert "[工具结果]" in result.output  # 展示了工具结果预览
    assert "已经写好。" in result.output  # 最终回答被打印
    # 工具结果作为 tool 消息回传给了模型
    assert fake.requests[1][-1]["content"] == "已写入 a.txt（2 字符）"


def test_denied_write_file_is_not_executed(monkeypatch: Any, tmp_path: Path) -> None:
    """用户输入 n：文件不会被写入，拒绝结果回传给模型。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "denied.txt", "content": "should not exist"}),
    )
    fake = FakeLLM([_tool_turn(call), _final("好的，没有写入。")])
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["--cwd", str(tmp_path), "写文件"], input="n\n")

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "denied.txt").exists()  # 没有执行写操作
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

    result = CliRunner().invoke(cli.main, ["--cwd", str(workspace), "读文件"])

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

    result = CliRunner().invoke(cli.main, ["hi"])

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

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", FailingLLM)

    result = CliRunner().invoke(cli.main, ["--cwd", str(tmp_path), "hi"])

    assert result.exit_code == 1
    assert "HTTP 500" in result.output


def test_keyboard_interrupt_exits_130(monkeypatch: Any) -> None:
    """Ctrl-C：应该提示已取消，并以 130 退出。"""

    async def interrupted(*args: Any, **kwargs: Any) -> None:
        # 模拟用户按 Ctrl-C 时抛出的 KeyboardInterrupt
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "_run_task", interrupted)  # 替换真正的任务函数

    result = CliRunner().invoke(cli.main, ["hi"])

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
        ["--cwd", str(tmp_path), "--permission", "read-only", "写文件"],
    )

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "a.txt").exists()
    assert "允许执行 write_file？" not in result.output  # 没有弹出审批提示
    tool_message = fake.requests[1][-1]
    assert "read-only" in tool_message["content"]
    assert "不允许执行 write_file" in tool_message["content"]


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
        ["--cwd", str(workspace), "--permission", "danger-full-access", "写文件"],
    )

    assert result.exit_code == 0, result.output
    assert (tmp_path / "outside.txt").read_text(encoding="utf-8") == "x"
    assert "[权限] danger-full-access" in result.output  # 有明确的危险提示
    assert "允许执行 write_file？" not in result.output  # 没有弹出审批提示


def test_help_lists_permission_options() -> None:
    """--help 里能看到权限选项和三个预设名。"""
    result = CliRunner().invoke(cli.main, ["--help"])

    assert result.exit_code == 0
    assert "--permission" in result.output
    for name in ("read-only", "workspace-write", "danger-full-access"):
        assert name in result.output
