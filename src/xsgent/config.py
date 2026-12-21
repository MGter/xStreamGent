"""配置加载：环境变量优先于配置文件，配置文件优先于默认值。

这个模块只做一件事：决定 API key、接口地址、模型名分别从哪里来。
供 cli.py 调用，其他模块不直接读环境变量。
"""

# 让类型注解延迟求值，这样注解里可以引用稍后才定义的类（Python 3.12 的兼容写法）。
from __future__ import annotations

import os  # 读取环境变量、获取用户主目录
import tomllib  # 标准库：解析 TOML 格式的配置文件
from collections.abc import Mapping  # 只读字典的类型，用来标注“环境变量字典”
from pathlib import Path  # 面向对象的文件路径

from pydantic import BaseModel, ConfigDict, SecretStr  # 配置模型、冻结配置、密钥包装

# 默认接口地址：OpenAI 官方 API。
DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 默认模型；用户可通过环境变量或配置文件覆盖。
DEFAULT_MODEL = "gpt-4o-mini"
# 默认上下文预算（估算 Token 数）；超过后 Agent 会裁剪较早的对话
DEFAULT_MAX_CONTEXT_TOKENS = 128_000
# 压缩上下文时默认保留的最近对话量（估算 Token）；实际还会被限制在预算的 1/4 内
DEFAULT_COMPACT_KEEP_TOKENS = 15_000
# 一个 /goal 目标最多自动推进多少轮
DEFAULT_GOAL_MAX_ROUNDS = 10
# 子代理：默认允许派生的最大深度（根会话深度 0，默认只允许一层）
DEFAULT_MAX_SUBAGENT_DEPTH = 1
# 子代理：同一委派树同时活跃的上限（满了直接拒绝，不排队）
DEFAULT_MAX_ACTIVE_SUBAGENTS = 4
# 子代理：单次执行超时（秒），超时后取消子会话
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 600
# 模型名最大长度（会话内 `/model` 与子代理 `model` 参数共用）
MAX_MODEL_NAME_LENGTH = 200
# 模型选择器标签与说明的最大长度
MAX_MODEL_LABEL_LENGTH = 80
MAX_MODEL_DESCRIPTION_LENGTH = 200
# 聊天里的默认显示名称
DEFAULT_AGENT_NAME = "xSgent"
DEFAULT_USER_NAME = "user"
MAX_NAME_LENGTH = 40

# 环境变量名按顺序查找，取第一个非空的值。
API_KEY_ENV = ("XSGENT_API_KEY", "OPENAI_API_KEY")
BASE_URL_ENV = ("XSGENT_BASE_URL", "OPENAI_BASE_URL")
MODEL_ENV = ("XSGENT_MODEL",)
MAX_CONTEXT_TOKENS_ENV = ("XSGENT_MAX_CONTEXT_TOKENS",)
COMPACT_KEEP_TOKENS_ENV = ("XSGENT_COMPACT_KEEP_TOKENS",)
GOAL_MAX_ROUNDS_ENV = ("XSGENT_GOAL_MAX_ROUNDS",)
JUDGE_MODEL_ENV = ("XSGENT_JUDGE_MODEL",)
MAX_SUBAGENT_DEPTH_ENV = ("XSGENT_MAX_SUBAGENT_DEPTH",)
MAX_ACTIVE_SUBAGENTS_ENV = ("XSGENT_MAX_ACTIVE_SUBAGENTS",)
SUBAGENT_TIMEOUT_ENV = ("XSGENT_SUBAGENT_TIMEOUT_SECONDS",)
AGENT_NAME_ENV = ("XSGENT_AGENT_NAME",)
USER_NAME_ENV = ("XSGENT_USER_NAME",)


class ConfigError(Exception):
    """配置缺失或无效时抛出的异常。"""


class ModelOption(BaseModel):
    """模型选择器的一项：实际模型 id、可读标签与可选说明。"""

    model_config = ConfigDict(frozen=True)

    model: str
    label: str
    description: str = ""


class Settings(BaseModel):
    """最终交给 LLM 使用的配置；继承 BaseModel 后字段会在创建时自动校验。"""

    model_config = ConfigDict(frozen=True)  # 创建后不允许再修改字段

    api_key: SecretStr  # 用 SecretStr 包住密钥：打印/日志里只会显示星号
    base_url: str = DEFAULT_BASE_URL  # 接口地址，默认值是上面的常量
    model: str = DEFAULT_MODEL  # 模型名，默认值是上面的常量
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS  # 上下文预算（估算 Token）
    compact_keep_tokens: int = DEFAULT_COMPACT_KEEP_TOKENS  # 压缩后保留的最近对话量
    goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS  # 单个目标最多自动推进轮数
    judge_model: str | None = None  # /goal 评估器用的模型；None 表示用主模型
    max_subagent_depth: int = DEFAULT_MAX_SUBAGENT_DEPTH  # 子代理最大嵌套深度
    max_active_subagents: int = DEFAULT_MAX_ACTIVE_SUBAGENTS  # 同时活跃的子代理上限
    subagent_timeout_seconds: int = DEFAULT_SUBAGENT_TIMEOUT_SECONDS  # 单次子代理超时（秒）
    agent_name: str = DEFAULT_AGENT_NAME  # 助手的显示名称
    user_name: str = DEFAULT_USER_NAME  # 用户的显示名称
    model_picker: tuple[ModelOption, ...] = ()  # 配置的模型选择器选项（按顺序）


def normalize_display_name(value: str, field_name: str = "名称") -> str:
    """去掉首尾空白并校验聊天显示名称；非法时抛 ValueError。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name}不能为空")
    if len(cleaned) > MAX_NAME_LENGTH:
        raise ValueError(f"{field_name}不能超过 {MAX_NAME_LENGTH} 个字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name}不能包含控制字符")
    return cleaned


def _normalize_picker_text(
    value: str,
    field_name: str,
    *,
    max_length: int,
    allow_empty: bool,
) -> str:
    """清理模型选择器的标签/说明：去空白、校验长度与控制字符。"""
    cleaned = value.strip()
    if not cleaned and not allow_empty:
        raise ValueError(f"{field_name}不能为空")
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name}不能超过 {max_length} 个字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name}不能包含控制字符")
    return cleaned


def _parse_model_picker(file_cfg: Mapping[str, object]) -> tuple[ModelOption, ...]:
    """解析配置文件里的 [[model_picker]] 数组；label 省略时用模型名。"""
    raw = file_cfg.get("model_picker")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "配置文件中的 model_picker 必须是 [[model_picker]] 表数组"
        )
    options: list[ModelOption] = []
    for index, item in enumerate(raw, start=1):
        prefix = f"model_picker 第 {index} 项"
        if not isinstance(item, dict):
            raise ConfigError(f"{prefix}必须是表（用 [[model_picker]] 定义）")
        raw_model = item.get("model")
        if not isinstance(raw_model, str):
            raise ConfigError(f"{prefix}的 model 必须是字符串")
        try:
            model = normalize_model_name(raw_model, f"{prefix}的 model")
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

        raw_label = item.get("label")
        if raw_label is None:
            label = model
        elif not isinstance(raw_label, str):
            raise ConfigError(f"{prefix}的 label 必须是字符串")
        else:
            try:
                label = _normalize_picker_text(
                    raw_label,
                    f"{prefix}的 label",
                    max_length=MAX_MODEL_LABEL_LENGTH,
                    allow_empty=False,
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc

        raw_description = item.get("description")
        if raw_description is None:
            description = ""
        elif not isinstance(raw_description, str):
            raise ConfigError(f"{prefix}的 description 必须是字符串")
        else:
            try:
                description = _normalize_picker_text(
                    raw_description,
                    f"{prefix}的 description",
                    max_length=MAX_MODEL_DESCRIPTION_LENGTH,
                    allow_empty=True,
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        options.append(ModelOption(model=model, label=label, description=description))
    return tuple(options)


def find_model_option(settings: Settings, model: str) -> ModelOption | None:
    """按实际模型 id 查配置的选择器项；重复时取第一项。"""
    for option in settings.model_picker:
        if option.model == model:
            return option
    return None


def model_label(settings: Settings, model: str) -> str:
    """模型的可读标签；未配置选择器项或标签与 id 相同时返回模型名。"""
    option = find_model_option(settings, model)
    if option is not None and option.label != option.model:
        return option.label
    return model


def model_display(settings: Settings, model: str) -> str:
    """给用户看的模型名：配置了可读标签时显示「标签（模型 id）」。"""
    label = model_label(settings, model)
    if label != model:
        return f"{label}（{model}）"
    return model


def normalize_model_name(value: str, field_name: str = "模型名") -> str:
    """去掉首尾空白并校验模型名：非空、不超长、不含控制字符。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name}不能为空")
    if len(cleaned) > MAX_MODEL_NAME_LENGTH:
        raise ValueError(f"{field_name}不能超过 {MAX_MODEL_NAME_LENGTH} 个字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name}不能包含控制字符")
    return cleaned


def xsgent_home() -> Path:
    """xsgent 的运行数据根目录：$XSGENT_HOME，未设置时用 ~/.xsgent。"""
    override = os.environ.get("XSGENT_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".xsgent"


def config_path() -> Path:
    """配置文件路径：默认 ~/.xsgent/config.toml。"""
    return xsgent_home() / "config.toml"  # “/” 运算符用来拼接路径


def _load_config_file(path: Path) -> dict[str, object]:
    """读取 TOML 配置文件；文件不存在时返回空字典（等于没有文件配置）。"""
    if not path.exists():  # 文件不存在
        return {}  # 返回空配置，不当作错误
    try:
        with path.open("rb") as fh:  # "rb"=二进制只读；with 结束时自动关闭文件
            data = tomllib.load(fh)  # 解析 TOML，得到普通字典
    except OSError as exc:  # 文件权限不足、读取失败等
        # 转成自己的异常类型，from exc 保留原始异常链方便排查
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    except tomllib.TOMLDecodeError as exc:  # TOML 语法错误
        raise ConfigError(f"配置文件 {path} 不是合法的 TOML：{exc}") from exc
    return data  # 返回解析后的键值字典


def _pick(
    env: Mapping[str, str],  # 环境变量字典；测试可以传入假字典
    env_names: tuple[str, ...],  # 依次尝试的环境变量名
    file_cfg: Mapping[str, object],  # 配置文件里的键值
    file_key: str,  # 配置文件里对应的键名
    default: str | None = None,  # 都找不到时的默认值；str | None 表示可以是 None
) -> str | None:
    """按 环境变量 → 配置文件 → 默认值 的顺序取一个配置值。"""
    for name in env_names:  # 逐个尝试环境变量名
        value = env.get(name, "").strip()  # 取不到就用空串；strip() 去掉首尾空白
        if value:  # 非空才算真正设置过
            return value  # 环境变量优先级最高，立即返回

    file_value = file_cfg.get(file_key)  # 再尝试配置文件里的值
    if file_value is not None:  # 配置文件里确实有这个键
        if not isinstance(file_value, str):  # TOML 里的值不是字符串就报错
            raise ConfigError(f"配置文件中的 {file_key} 必须是字符串")
        if file_value.strip():  # 忽略只含空白的值
            return file_value.strip()  # 配置文件的优先级低于环境变量
    return default  # 都没找到，返回默认值


def _pick_int(
    env: Mapping[str, str],  # 环境变量字典
    env_names: tuple[str, ...],  # 依次尝试的环境变量名
    file_cfg: Mapping[str, object],  # 配置文件里的键值
    file_key: str,  # 配置文件里对应的键名
    default: int,  # 都找不到时的默认值
) -> int:
    """按 环境变量 → 配置文件 → 默认值 取一个正整数配置。"""
    for name in env_names:  # 环境变量的值是字符串，需要自己转成 int
        raw = env.get(name, "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError as exc:
                raise ConfigError(f"环境变量 {name} 必须是正整数：{raw!r}") from exc
            if value <= 0:
                raise ConfigError(f"环境变量 {name} 必须是正整数：{raw!r}")
            return value

    file_value = file_cfg.get(file_key)  # TOML 里可以写成整数
    if file_value is not None:
        if isinstance(file_value, bool) or not isinstance(file_value, (int, str)):
            raise ConfigError(f"配置文件中的 {file_key} 必须是正整数")
        try:
            value = int(file_value)
        except ValueError as exc:
            raise ConfigError(f"配置文件中的 {file_key} 必须是正整数") from exc
        if value <= 0:
            raise ConfigError(f"配置文件中的 {file_key} 必须是正整数")
        return value
    return default


def load_settings(
    *,
    env: Mapping[str, str] | None = None,  # 开头的 * 让这些参数只能按名字传入
    path: Path | None = None,
) -> Settings:
    """加载配置。优先级：环境变量 > 配置文件 > 默认值。"""
    env = os.environ if env is None else env  # 默认用进程真实的环境变量
    path = config_path() if path is None else path  # 默认用标准配置路径
    file_cfg = _load_config_file(path)  # 先把配置文件读进字典

    api_key = _pick(env, API_KEY_ENV, file_cfg, "api_key")  # 查找 API key
    if not api_key:  # 没有 key 无法调用模型，直接报错
        raise ConfigError(
            "未配置 API key：请设置环境变量 XSGENT_API_KEY（或 OPENAI_API_KEY），"
            f"或在 {path} 中写入 api_key"
        )

    base_url = _pick(env, BASE_URL_ENV, file_cfg, "base_url", DEFAULT_BASE_URL)
    model = _pick(env, MODEL_ENV, file_cfg, "model", DEFAULT_MODEL)
    max_context_tokens = _pick_int(
        env, MAX_CONTEXT_TOKENS_ENV, file_cfg, "max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS
    )
    compact_keep_tokens = _pick_int(
        env,
        COMPACT_KEEP_TOKENS_ENV,
        file_cfg,
        "compact_keep_tokens",
        DEFAULT_COMPACT_KEEP_TOKENS,
    )
    goal_max_rounds = _pick_int(
        env,
        GOAL_MAX_ROUNDS_ENV,
        file_cfg,
        "goal_max_rounds",
        DEFAULT_GOAL_MAX_ROUNDS,
    )
    judge_model = _pick(env, JUDGE_MODEL_ENV, file_cfg, "judge_model")
    max_subagent_depth = _pick_int(
        env,
        MAX_SUBAGENT_DEPTH_ENV,
        file_cfg,
        "max_subagent_depth",
        DEFAULT_MAX_SUBAGENT_DEPTH,
    )
    max_active_subagents = _pick_int(
        env,
        MAX_ACTIVE_SUBAGENTS_ENV,
        file_cfg,
        "max_active_subagents",
        DEFAULT_MAX_ACTIVE_SUBAGENTS,
    )
    subagent_timeout_seconds = _pick_int(
        env,
        SUBAGENT_TIMEOUT_ENV,
        file_cfg,
        "subagent_timeout_seconds",
        DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    )
    agent_name_raw = _pick(env, AGENT_NAME_ENV, file_cfg, "agent_name", DEFAULT_AGENT_NAME)
    user_name_raw = _pick(env, USER_NAME_ENV, file_cfg, "user_name", DEFAULT_USER_NAME)
    model_picker = _parse_model_picker(file_cfg)
    assert base_url is not None  # 给类型检查器的提示：这里肯定不是 None
    assert model is not None  # 同上
    assert agent_name_raw is not None  # 同上
    assert user_name_raw is not None  # 同上
    if not base_url.startswith(("http://", "https://")):  # 简单校验 URL 前缀
        raise ConfigError(f"base_url 必须以 http:// 或 https:// 开头：{base_url}")
    try:
        agent_name = normalize_display_name(agent_name_raw, "agent_name")
        user_name = normalize_display_name(user_name_raw, "user_name")
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    # 创建配置对象；SecretStr 把明文 key 包起来，避免被意外打印出来
    return Settings(
        api_key=SecretStr(api_key),
        base_url=base_url,
        model=model,
        max_context_tokens=max_context_tokens,
        compact_keep_tokens=compact_keep_tokens,
        goal_max_rounds=goal_max_rounds,
        judge_model=judge_model,
        max_subagent_depth=max_subagent_depth,
        max_active_subagents=max_active_subagents,
        subagent_timeout_seconds=subagent_timeout_seconds,
        agent_name=agent_name,
        user_name=user_name,
        model_picker=model_picker,
    )
