"""CLI 的单元测试；用假实现替换配置加载和模型调用，不访问网络。"""

from __future__ import annotations

from collections.abc import AsyncIterator  # 假 LLM.stream 返回的类型
from typing import Any  # monkeypatch 参数等“任意类型”

from click.testing import CliRunner  # 在测试里模拟执行 Click 命令并抓取输出
from pydantic import SecretStr  # 构造测试配置

from gent import cli  # 被测模块；monkeypatch 会替换它里面的名字
from gent.config import ConfigError, Settings  # 配置异常与配置对象
from gent.llm import LLMError  # 模型错误


def _settings() -> Settings:
    """造一份测试用配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def test_streams_answer_to_stdout(monkeypatch: Any) -> None:
    """正常路径：CLI 把流式片段打印出来，并正确组装用户问题。"""
    captured: dict[str, Any] = {}  # 用来记住假 LLM 收到的参数，供断言使用

    class FakeLLM:
        """假的 LLM 类：不联网，只返回两段固定文本。"""

        def __init__(self, settings: Settings) -> None:
            captured["settings"] = settings  # 记录传入的配置

        async def stream(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
            captured["messages"] = messages  # 记录发给模型的消息
            yield "hello "  # 第一段
            yield "world"  # 第二段

    # monkeypatch 会在测试结束后自动恢复原值；
    # setattr(模块, "名字", 新值) 把模块里的函数/类临时换掉
    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", FakeLLM)

    # CliRunner 模拟 `gent 用一句话 介绍 TCP` 这样的命令行调用
    result = CliRunner().invoke(cli.main, ["用一句话", "介绍 TCP"])

    assert result.exit_code == 0, result.output  # 成功退出；失败时打印输出便于排查
    assert "hello world" in result.output  # 两段被连续打印
    assert result.output.rstrip().endswith("hello world")  # 末尾多一个换行后仍以它结尾
    # 两个参数应该用空格拼成一句，并作为 user 消息发送
    assert captured["messages"][1] == {"role": "user", "content": "用一句话 介绍 TCP"}


def test_config_error_is_reported(monkeypatch: Any) -> None:
    """配置错误：应该打印错误信息并以退出码 1 结束。"""
    def fail() -> Settings:
        # 模拟 load_settings 抛错
        raise ConfigError("未配置 API key")

    monkeypatch.setattr(cli, "load_settings", fail)  # 替换配置加载函数

    result = CliRunner().invoke(cli.main, ["hi"])

    assert result.exit_code == 1
    assert "未配置 API key" in result.output


def test_llm_error_is_reported(monkeypatch: Any) -> None:
    """模型请求失败：应该打印错误信息并以退出码 1 结束。"""
    class FailingLLM:
        """假的 LLM：一调用 stream 就抛错。"""

        def __init__(self, settings: Settings) -> None:
            pass  # 不需要保存配置

        async def stream(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
            raise LLMError("API 请求失败（HTTP 500）：boom")  # 模拟请求失败
            yield ""  # pragma: no cover  # 让函数在语法上成为异步生成器

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "LLM", FailingLLM)

    result = CliRunner().invoke(cli.main, ["hi"])

    assert result.exit_code == 1
    assert "HTTP 500" in result.output


def test_keyboard_interrupt_exits_130(monkeypatch: Any) -> None:
    """Ctrl-C：应该提示已取消，并以 130 退出。"""
    async def interrupted(settings: Settings, question: str, console: Any) -> None:
        # 模拟用户按 Ctrl-C 时抛出的 KeyboardInterrupt
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "load_settings", _settings)
    monkeypatch.setattr(cli, "_ask", interrupted)  # 替换真正的提问函数

    result = CliRunner().invoke(cli.main, ["hi"])

    assert result.exit_code == 130
    assert "已取消" in result.output
