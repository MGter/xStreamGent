"""配置加载的单元测试；不访问网络，也不读取真实环境变量。"""

from __future__ import annotations

from pathlib import Path  # 路径类型标注
from typing import Any

import pytest  # 测试框架；pytest.raises 用来断言会抛异常

from xsgent.config import (
    DEFAULT_AGENT_NAME,  # 默认助手名称
    DEFAULT_BASE_URL,  # 默认接口地址常量
    DEFAULT_COMPACT_KEEP_TOKENS,  # 默认压缩保留量
    DEFAULT_MAX_CONTEXT_TOKENS,  # 默认上下文预算常量
    DEFAULT_MODEL,  # 默认模型名常量
    DEFAULT_USER_NAME,  # 默认用户名
    ConfigError,  # 配置错误异常
    ModelOption,  # 模型选择器项
    config_path,  # 配置文件路径
    find_model_option,
    load_settings,  # 被测函数
    model_display,
)


def _write(tmp_path: Path, text: str) -> Path:
    """在测试专用临时目录里写一个 config.toml，返回它的路径。"""
    # tmp_path 是 pytest 自动提供的临时目录，每个测试各不相同
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")  # 以 UTF-8 写入文本
    return path


def test_env_overrides_file(tmp_path: Path) -> None:
    """环境变量里的值应该覆盖配置文件里的值。"""
    path = _write(  # 先写一份配置文件
        tmp_path,
        'api_key = "file-key"\n'  # \n 是换行符
        'base_url = "http://file.example/v1"\n'
        'model = "file-model"\n',
    )
    settings = load_settings(
        env={  # 直接传入假的环境变量字典，不依赖真实进程环境
            "XSGENT_API_KEY": "env-key",
            "XSGENT_BASE_URL": "http://env.example/v1",
            "XSGENT_MODEL": "env-model",
        },
        path=path,  # 指定上一步创建的配置文件
    )
    assert settings.api_key.get_secret_value() == "env-key"  # 取出明文再比较
    assert settings.base_url == "http://env.example/v1"
    assert settings.model == "env-model"


def test_file_is_used_when_env_missing(tmp_path: Path) -> None:
    """环境变量没有提供时，应该使用配置文件里的值。"""
    path = _write(
        tmp_path,
        'api_key = "file-key"\nbase_url = "http://file.example/v1"\nmodel = "file-model"\n',
    )
    settings = load_settings(env={}, path=path)  # env={} 表示一个环境变量都没有
    assert settings.api_key.get_secret_value() == "file-key"
    assert settings.base_url == "http://file.example/v1"
    assert settings.model == "file-model"


def test_missing_file_uses_defaults(tmp_path: Path) -> None:
    """配置文件不存在时，base_url 和 model 使用默认值。"""
    # 指向一个不存在的文件
    settings = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "nope.toml")
    assert settings.base_url == DEFAULT_BASE_URL
    assert settings.model == DEFAULT_MODEL
    assert settings.max_context_tokens == DEFAULT_MAX_CONTEXT_TOKENS
    assert settings.compact_keep_tokens == DEFAULT_COMPACT_KEEP_TOKENS
    assert settings.agent_name == DEFAULT_AGENT_NAME
    assert settings.user_name == DEFAULT_USER_NAME
    assert settings.agent_name == "xSgent"
    assert settings.user_name == "user"


def test_openai_key_is_fallback(tmp_path: Path) -> None:
    """没有 XSGENT_API_KEY 时，可以从 OPENAI_API_KEY 取 key。"""
    settings = load_settings(env={"OPENAI_API_KEY": "openai-key"}, path=tmp_path / "nope.toml")
    assert settings.api_key.get_secret_value() == "openai-key"


def test_gent_key_beats_openai_key(tmp_path: Path) -> None:
    """XSGENT_API_KEY 的优先级高于 OPENAI_API_KEY。"""
    settings = load_settings(
        env={"XSGENT_API_KEY": "xsgent-key", "OPENAI_API_KEY": "openai-key"},
        path=tmp_path / "nope.toml",
    )
    assert settings.api_key.get_secret_value() == "xsgent-key"


def test_blank_env_falls_back_to_file(tmp_path: Path) -> None:
    """环境变量只有空白时视为未设置，继续使用配置文件。"""
    path = _write(tmp_path, 'api_key = "file-key"\n')
    settings = load_settings(env={"XSGENT_API_KEY": "   "}, path=path)
    assert settings.api_key.get_secret_value() == "file-key"


def test_missing_key_raises(tmp_path: Path) -> None:
    """三个来源都没有 key 时，应该抛出 ConfigError 且提示变量名。"""
    # pytest.raises 断言 with 块里的代码会抛出指定异常；
    # match 是用正则匹配异常信息里的文字
    with pytest.raises(ConfigError, match="XSGENT_API_KEY"):
        load_settings(env={}, path=tmp_path / "nope.toml")


def test_invalid_toml_raises(tmp_path: Path) -> None:
    """配置文件语法错误时，应该抛出 ConfigError 并提示 TOML。"""
    path = _write(tmp_path, "api_key = [")  # 故意写坏的 TOML
    with pytest.raises(ConfigError, match="TOML"):
        load_settings(env={}, path=path)


def test_invalid_base_url_raises(tmp_path: Path) -> None:
    """base_url 不以 http(s) 开头时，应该抛出 ConfigError。"""
    with pytest.raises(ConfigError, match="base_url"):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_BASE_URL": "ftp://example"},
            path=tmp_path / "nope.toml",
        )


def test_non_string_file_value_raises(tmp_path: Path) -> None:
    """配置文件里的值必须是字符串，写成数字应该报错。"""
    path = _write(tmp_path, 'api_key = "k"\nmodel = 123\n')  # model 故意写成数字
    with pytest.raises(ConfigError, match="model"):
        load_settings(env={}, path=path)


def test_max_context_tokens_from_env(tmp_path: Path) -> None:
    """上下文预算可以从环境变量读取（字符串转成整数）。"""
    settings = load_settings(
        env={"XSGENT_API_KEY": "k", "XSGENT_MAX_CONTEXT_TOKENS": "4096"},
        path=tmp_path / "nope.toml",
    )
    assert settings.max_context_tokens == 4096


def test_max_context_tokens_from_file(tmp_path: Path) -> None:
    """TOML 里可以直接把上下文预算写成整数。"""
    path = _write(tmp_path, 'api_key = "k"\nmax_context_tokens = 2048\n')
    settings = load_settings(env={}, path=path)
    assert settings.max_context_tokens == 2048


def test_invalid_max_context_tokens_raises(tmp_path: Path) -> None:
    """非整数、0、负数都应该报配置错误。"""
    for bad in ("abc", "0", "-5"):
        with pytest.raises(ConfigError, match="XSGENT_MAX_CONTEXT_TOKENS"):
            load_settings(
                env={"XSGENT_API_KEY": "k", "XSGENT_MAX_CONTEXT_TOKENS": bad},
                path=tmp_path / "nope.toml",
            )

    path = _write(tmp_path, 'api_key = "k"\nmax_context_tokens = "abc"\n')
    with pytest.raises(ConfigError, match="max_context_tokens"):
        load_settings(env={}, path=path)


def test_compact_keep_tokens_from_env_and_file(tmp_path: Path) -> None:
    """压缩保留量支持环境变量和 TOML 整数；非法值报配置错误。"""
    from_env = load_settings(
        env={"XSGENT_API_KEY": "k", "XSGENT_COMPACT_KEEP_TOKENS": "2048"},
        path=tmp_path / "nope.toml",
    )
    assert from_env.compact_keep_tokens == 2048

    path = _write(tmp_path, 'api_key = "k"\ncompact_keep_tokens = 4096\n')
    assert load_settings(env={}, path=path).compact_keep_tokens == 4096

    for bad in ("abc", "0", "-1"):
        with pytest.raises(ConfigError, match="XSGENT_COMPACT_KEEP_TOKENS"):
            load_settings(
                env={"XSGENT_API_KEY": "k", "XSGENT_COMPACT_KEEP_TOKENS": bad},
                path=tmp_path / "nope.toml",
            )


def test_names_from_env_and_file(tmp_path: Path) -> None:
    """名称支持环境变量覆盖配置文件，也允许中文和空格。"""
    path = _write(
        tmp_path,
        'api_key = "k"\nagent_name = "文件助手"\nuser_name = "文件用户"\n',
    )
    from_file = load_settings(env={}, path=path)
    assert from_file.agent_name == "文件助手"
    assert from_file.user_name == "文件用户"

    from_env = load_settings(
        env={"XSGENT_API_KEY": "k", "XSGENT_AGENT_NAME": "xSgent", "XSGENT_USER_NAME": "用户 A"},
        path=path,
    )
    assert from_env.agent_name == "xSgent"
    assert from_env.user_name == "用户 A"


def test_config_path_uses_xsgent_home(monkeypatch: Any, tmp_path: Path) -> None:
    """配置默认放在 $XSGENT_HOME/config.toml，也就是 ~/.xsgent/config.toml。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    assert config_path() == tmp_path / "xsgent-home" / "config.toml"


def test_invalid_names_raise_config_error(tmp_path: Path) -> None:
    """过长或包含控制字符的名称按配置错误处理。"""
    for key, value in (
        ("XSGENT_AGENT_NAME", "x" * 41),
        ("XSGENT_USER_NAME", "a\nb"),
    ):
        with pytest.raises(ConfigError, match="不能"):
            load_settings(env={"XSGENT_API_KEY": "k", key: value}, path=tmp_path / "nope.toml")


def test_model_picker_from_file(tmp_path: Path) -> None:
    """[[model_picker]] 解析成有序选项；省略 label 时用模型名。"""
    path = _write(
        tmp_path,
        'api_key = "k"\n'
        "[[model_picker]]\n"
        'model = "group/swam[1m]"\n'
        'label = "swarm · routing group"\n'
        'description = "via magpie"\n'
        "[[model_picker]]\n"
        'model = "gpt-mini"\n',
    )
    settings = load_settings(env={}, path=path)
    assert settings.model_picker == (
        ModelOption(
            model="group/swam[1m]",
            label="swarm · routing group",
            description="via magpie",
        ),
        ModelOption(model="gpt-mini", label="gpt-mini", description=""),
    )
    assert model_display(settings, "group/swam[1m]") == ("swarm · routing group（group/swam[1m]）")
    assert model_display(settings, "gpt-mini") == "gpt-mini"
    assert model_display(settings, "other") == "other"
    found = find_model_option(settings, "group/swam[1m]")
    assert found is not None and found.label == "swarm · routing group"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('model_picker = "x"\n', "model_picker"),
        ('[[model_picker]]\nlabel = "无模型"\n', "model"),
        ("[[model_picker]]\nmodel = 123\n", "model"),
        ('[[model_picker]]\nmodel = "m"\nlabel = 123\n', "label"),
        ('[[model_picker]]\nmodel = "m"\nlabel = "   "\n', "label"),
        ('[[model_picker]]\nmodel = "m"\nlabel = "a\\nb"\n', "label"),
        ('[[model_picker]]\nmodel = "m"\ndescription = 123\n', "description"),
        ('[[model_picker]]\nmodel = "m"\nlabel = "' + "x" * 81 + '"\n', "label"),
    ],
)
def test_invalid_model_picker_raises(tmp_path: Path, body: str, message: str) -> None:
    """模型选择器配置非法时给出带定位信息的 ConfigError。"""
    path = _write(tmp_path, 'api_key = "k"\n' + body)
    with pytest.raises(ConfigError, match=message):
        load_settings(env={}, path=path)


def test_loop_and_llm_limits_from_env_and_file(tmp_path: Path) -> None:
    """max_turns / llm_max_retries / llm_timeout_seconds：默认值、配置文件与环境变量。"""
    from xsgent.config import (
        DEFAULT_LLM_MAX_RETRIES,
        DEFAULT_LLM_TIMEOUT_SECONDS,
        DEFAULT_MAX_TURNS,
    )

    settings = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "missing.toml")
    assert (settings.max_turns, settings.llm_max_retries, settings.llm_timeout_seconds) == (
        DEFAULT_MAX_TURNS,
        DEFAULT_LLM_MAX_RETRIES,
        DEFAULT_LLM_TIMEOUT_SECONDS,
    )
    path = _write(tmp_path, 'api_key = "k"\nmax_turns = 50\nllm_max_retries = 2\n')
    settings = load_settings(env={"XSGENT_LLM_TIMEOUT_SECONDS": "90"}, path=path)
    assert (settings.max_turns, settings.llm_max_retries, settings.llm_timeout_seconds) == (
        50,
        2,
        90,
    )
    with pytest.raises(ConfigError, match="max_turns"):
        load_settings(env={}, path=_write(tmp_path, 'api_key = "k"\nmax_turns = 0\n'))


def test_instructions_clean_threshold_defaults_on_and_zero_disables(tmp_path: Path) -> None:
    """项目指令清洗默认按 4000 tokens 开启；配置 0 关闭，负数报错。"""
    from xsgent.config import DEFAULT_INSTRUCTIONS_CLEAN_THRESHOLD, _pick_clean_threshold

    assert _pick_clean_threshold({}, {}) == DEFAULT_INSTRUCTIONS_CLEAN_THRESHOLD
    assert _pick_clean_threshold({}, {"instructions_clean_threshold": 0}) is None
    assert _pick_clean_threshold({"XSGENT_INSTRUCTIONS_CLEAN_THRESHOLD": "8000"}, {}) == 8000
    with pytest.raises(ConfigError):
        _pick_clean_threshold({}, {"instructions_clean_threshold": -1})


def test_auto_review_config_defaults_and_parsing(tmp_path: Path) -> None:
    """[auto_review] 默认关闭；可开启并配置超时，评审模型走 [aux_models].auto_review。"""
    from xsgent.config import resolve_aux_model

    base = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "missing.toml")
    assert base.auto_review.enabled is False
    assert base.auto_review.timeout_seconds == 15.0
    assert resolve_aux_model(base, "auto_review") == base.model

    path = _write(
        tmp_path,
        'api_key = "k"\n'
        "[auto_review]\n"
        "enabled = true\n"
        "timeout_seconds = 5\n"
        "[aux_models]\n"
        'auto_review = "review-model"\n',
    )
    settings = load_settings(env={}, path=path)
    assert settings.auto_review.enabled is True
    assert settings.auto_review.timeout_seconds == 5.0
    assert settings.aux_models.auto_review == "review-model"
    assert resolve_aux_model(settings, "auto_review") == "review-model"


def test_auto_review_config_env_overrides_and_validation(tmp_path: Path) -> None:
    """环境变量覆盖文件配置；未知键与非法值直接报错。"""
    path = _write(tmp_path, 'api_key = "k"\n[auto_review]\nenabled = true\n')
    settings = load_settings(
        env={
            "XSGENT_AUTO_REVIEW_ENABLED": "false",
            "XSGENT_AUTO_REVIEW_TIMEOUT_SECONDS": "7.5",
            "XSGENT_AUTO_REVIEW_MODEL": "env-review",
        },
        path=path,
    )
    assert settings.auto_review.enabled is False
    assert settings.auto_review.timeout_seconds == 7.5
    assert settings.aux_models.auto_review == "env-review"

    with pytest.raises(ConfigError, match="未知配置项"):
        load_settings(env={}, path=_write(tmp_path, 'api_key = "k"\n[auto_review]\nfoo = 1\n'))
    with pytest.raises(ConfigError, match="timeout_seconds"):
        load_settings(
            env={}, path=_write(tmp_path, 'api_key = "k"\n[auto_review]\ntimeout_seconds = 0\n')
        )
    with pytest.raises(ConfigError, match="enabled"):
        load_settings(env={"XSGENT_AUTO_REVIEW_ENABLED": "maybe"}, path=path)


def test_tui_settings_roundtrip_aux_auto_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tui-settings.json 的 aux_models 能保存并恢复 auto_review 评审模型。"""
    from xsgent.app.preferences import load_tui_settings, save_settings

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    base = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "missing.toml")
    updated = base.model_copy(
        update={"aux_models": base.aux_models.model_copy(update={"auto_review": "fast-model"})}
    )
    save_settings(base, updated)
    assert load_tui_settings(base).aux_models.auto_review == "fast-model"
