"""配置加载：环境变量优先于配置文件，配置文件优先于默认值。

这个模块只做一件事：决定 API key、接口地址、模型名分别从哪里来。
供 cli.py 调用，其他模块不直接读环境变量。
"""

# 让类型注解延迟求值，这样注解里可以引用稍后才定义的类（Python 3.12 的兼容写法）。
from __future__ import annotations

import contextlib  # 写临时文件失败时的清理
import json  # 界面保存的模型来源（providers.json）
import math  # 校验价格配置里的有限数值
import os  # 读取环境变量、获取用户主目录
import re  # 校验 MCP 服务器名
import tempfile  # 原子写入 providers.json
import tomllib  # 标准库：解析 TOML 格式的配置文件
from collections.abc import Mapping, Sequence  # 只读字典 / 序列的类型
from dataclasses import dataclass  # 模型路由结果
from pathlib import Path  # 面向对象的文件路径
from typing import Any, Literal
from urllib.parse import urlsplit  # 校验 API 地址

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from xsgent.context_policy import (
    ContextPolicyError,
    ContextRatioProfile,
    validate_ratio_profile,
)
from xsgent.media_policy import MediaSettings
from xsgent.paths import (  # 重导出路径与身份环境变量常量（打破与 persona 的循环依赖）
    AGENT_NAME_ENV as AGENT_NAME_ENV,
)
from xsgent.paths import (
    USER_NAME_ENV as USER_NAME_ENV,
)
from xsgent.paths import (
    xsgent_home as xsgent_home,
)
from xsgent.persona import load_identity

# 默认接口地址：OpenAI 官方 API。
DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 默认模型；用户可通过环境变量或配置文件覆盖。
DEFAULT_MODEL = "gpt-4o-mini"
# 默认上下文预算（估算 Token 数）；超过后 Agent 会裁剪较早的对话
DEFAULT_MAX_CONTEXT_TOKENS = 256_000
# 压缩上下文时默认保留的最近对话量（估算 Token）；实际还会被限制在预算的 1/4 内
DEFAULT_COMPACT_KEEP_TOKENS = 15_000
# 一个 /goal 目标最多自动推进多少轮
DEFAULT_GOAL_MAX_ROUNDS = 10
# 单个回合内最多请求模型多少次（工具循环上限）
DEFAULT_MAX_TURNS = 400
# 一次性子代理单个回合内最多请求模型多少次（防止子代理无限空转）
DEFAULT_SUBAGENT_MAX_TURNS = 100
# 模型请求失败（429/5xx/连接错误）时 SDK 自动重试的次数（指数退避，遵守 retry-after）
DEFAULT_LLM_MAX_RETRIES = 4
# 单次模型请求超时（秒）；推理模型与长输出需要较长时间
DEFAULT_LLM_TIMEOUT_SECONDS = 600
# shell 命令（run_command）的默认超时（秒）
DEFAULT_COMMAND_TIMEOUT_SECONDS = 120
# 子代理：默认允许派生的最大深度（根会话深度 0，默认只允许一层）
DEFAULT_MAX_SUBAGENT_DEPTH = 1
# 子代理：同一委派树同时活跃的上限（满了直接拒绝，不排队）
DEFAULT_MAX_ACTIVE_SUBAGENTS = 4
# 子代理：单次执行超时（秒），超时后取消子会话
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 1200
# 子代理：默认不继承外部 MCP 工具与说明（避免挤占上下文；需要时由调用方显式指定）
DEFAULT_SUBAGENT_INHERIT_MCP = False
# 统一分支协作引擎（设计 0017 §6.2；旧 subagent_* 键继续作平滑回退）
DEFAULT_MAX_ACTIVE_BRANCHES = 4
DEFAULT_MAX_BRANCH_DEPTH = 2
DEFAULT_MAX_IDLE_BRANCHES = 12
DEFAULT_BRANCH_DEFAULT_CONTEXT = "summary"
DEFAULT_BRANCH_ROUTER_ENABLED = True
DEFAULT_BRANCH_ROUTER_EFFORT = "low"
DEFAULT_BRANCH_MAX_ACTIVE_ROUTERS = 2
DEFAULT_BRANCH_ROUTER_DEBOUNCE_MS = 800
DEFAULT_BRANCH_PRUNE_POLICY = "mark_stale"
# 设计 0028 §7：verifier 成本护栏与验收增强
DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS = 180
DEFAULT_BRANCH_VERIFIER_MAX_TURNS = 15
DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT = 400_000
DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS = True
DEFAULT_BRANCH_REQUIRE_VERIFIER_CHECKS = False
# 设计 0030：执行策略开关（off / observe / enforce）
# 审计修复 #1：默认启用分级稳健策略（仍支持配置/环境变量覆盖为 off/observe/enforce）
POLICY_MODES = ("off", "observe", "enforce")
DEFAULT_POLICY_MODE = "off"
DEFAULT_BRANCH_BUDGET_MODE = "enforce"
DEFAULT_FILE_HINT_MODE = "observe"
DEFAULT_READ_BUDGET_MODE = "observe"
DEFAULT_REQUEST_GUARD_MODE = "enforce"
DEFAULT_CLAIM_GATE_MODE = "enforce"
DEFAULT_EFFORT_POLICY_MODE = "observe"
POLICY_DEFAULT_MODES: dict[str, str] = {
    "branch_budget_mode": DEFAULT_BRANCH_BUDGET_MODE,
    "file_hint_mode": DEFAULT_FILE_HINT_MODE,
    "read_budget_mode": DEFAULT_READ_BUDGET_MODE,
    "request_guard_mode": DEFAULT_REQUEST_GUARD_MODE,
    "claim_gate_mode": DEFAULT_CLAIM_GATE_MODE,
    "effort_policy_mode": DEFAULT_EFFORT_POLICY_MODE,
}
DEFAULT_BRANCH_BUDGET_EXTENSION_SECONDS = 600
DEFAULT_BRANCH_BUDGET_HARD_CAP_SECONDS = 0
DEFAULT_REQUEST_GUARD_NO_PROGRESS_SECONDS = 0.0
DEFAULT_REQUEST_GUARD_ABSOLUTE_CAP_SECONDS = 0.0
TOOL_DISCOVERY_GROUPS = ("symbols", "analysis", "remote", "background", "lsp", "toolchain")
DEFAULT_WORKTREE_POST_APPLY_CMD: str | None = None
BRANCH_CONTEXT_MODES = ("clean", "summary", "fork")
BRANCH_PRUNE_POLICIES = ("mark_stale", "auto_stop", "disabled")
# 同一批只读工具/子代理同时执行的数量上限（信号量限流）
DEFAULT_MAX_PARALLEL_TOOLS = 20
# 结构化输出校验失败后最多尝试多少次（含第一次）
DEFAULT_STRUCTURED_MAX_ATTEMPTS = 3
# 下一问建议：默认每次生成 3 条，设置界面可在 1-5 条之间调整
DEFAULT_SUGGEST_COUNT = 3
SUGGEST_COUNT_MIN = 1
SUGGEST_COUNT_MAX = 5
# 网页搜索：[web_search] 配置或 XSGENT_WEB_SEARCH_* 环境变量
WEB_SEARCH_PROVIDERS = ("deepseek", "deepseek-official", "tavily", "brave", "serper", "searxng")
DEFAULT_WEB_SEARCH_PROVIDER = "deepseek"
DEFAULT_WEB_SEARCH_MODEL = "deepseek-v4-flash"
DEFAULT_WEB_SEARCH_MAX_TOKENS = 4096
DEFAULT_WEB_SEARCH_MAX_USES = 5
DEFAULT_WEB_SEARCH_MAX_RESULTS = 5
DEFAULT_WEB_SEARCH_MAX_QUERIES = 10
DEFAULT_WEB_SEARCH_RPS = 5
DEFAULT_WEB_SEARCH_FETCH_MAX_CHARS = 200_000
DEFAULT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS = 3000
DEFAULT_WEB_SEARCH_MAX_INFLIGHT_ASYNC = 3
DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS = 20.0
DEFAULT_INSTRUCTIONS_CLEAN_THRESHOLD = 4000  # 项目指令清洗阈值（估算 tokens）；配置 0 关闭
# 模型名最大长度（会话内 `/model` 与子代理 `model` 参数共用）
MAX_MODEL_NAME_LENGTH = 200
# 模型选择器标签与说明的最大长度
MAX_MODEL_LABEL_LENGTH = 80
MAX_MODEL_DESCRIPTION_LENGTH = 200
# MCP：连接（启动 + 握手 + 列工具）超时与单次工具调用超时（秒）
DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS = 30.0
DEFAULT_MCP_TOOL_TIMEOUT_SECONDS = 120.0
# 首轮最多等待 MCP 服务器就绪的宽限时间（秒）；超时后后台继续握手，不阻塞回合
DEFAULT_MCP_STARTUP_GRACE_SECONDS = 0.3
# MCP 服务器名：只允许字母、数字、下划线和连字符（会拼进工具名 mcp__<server>__<tool>）
MCP_SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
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
MAX_TURNS_ENV = ("XSGENT_MAX_TURNS",)
SUBAGENT_MAX_TURNS_ENV = ("XSGENT_SUBAGENT_MAX_TURNS",)
LLM_MAX_RETRIES_ENV = ("XSGENT_LLM_MAX_RETRIES",)
LLM_TIMEOUT_ENV = ("XSGENT_LLM_TIMEOUT_SECONDS",)
COMMAND_TIMEOUT_ENV = ("XSGENT_COMMAND_TIMEOUT_SECONDS",)
JUDGE_MODEL_ENV = ("XSGENT_JUDGE_MODEL",)
TITLE_MODEL_ENV = ("XSGENT_TITLE_MODEL",)
SUGGEST_MODEL_ENV = ("XSGENT_SUGGEST_MODEL",)
COMPACTION_MODEL_ENV = ("XSGENT_COMPACTION_MODEL",)
WEB_DIGEST_MODEL_ENV = ("XSGENT_WEB_DIGEST_MODEL",)
AUTO_REVIEW_MODEL_ENV = ("XSGENT_AUTO_REVIEW_MODEL",)
AUTO_REVIEW_ENABLED_ENV = ("XSGENT_AUTO_REVIEW_ENABLED",)
AUTO_REVIEW_TIMEOUT_ENV = ("XSGENT_AUTO_REVIEW_TIMEOUT_SECONDS",)
INSTRUCTIONS_CLEAN_THRESHOLD_ENV = ("XSGENT_INSTRUCTIONS_CLEAN_THRESHOLD",)
INSTRUCTIONS_CLEAN_MODEL_ENV = ("XSGENT_INSTRUCTIONS_CLEAN_MODEL",)
ADDITIONAL_DIRS_ENV = ("XSGENT_ADDITIONAL_DIRS",)
MAX_SUBAGENT_DEPTH_ENV = ("XSGENT_MAX_SUBAGENT_DEPTH",)
MAX_ACTIVE_SUBAGENTS_ENV = ("XSGENT_MAX_ACTIVE_SUBAGENTS",)
SUBAGENT_TIMEOUT_ENV = ("XSGENT_SUBAGENT_TIMEOUT_SECONDS",)
SUBAGENT_MODEL_ENV = ("XSGENT_SUBAGENT_MODEL",)
SUBAGENT_REASONING_EFFORT_ENV = ("XSGENT_SUBAGENT_REASONING_EFFORT",)
SUBAGENT_INHERIT_MCP_ENV = ("XSGENT_SUBAGENT_INHERIT_MCP",)
MAX_ACTIVE_BRANCHES_ENV = ("XSGENT_MAX_ACTIVE_BRANCHES",)
MAX_BRANCH_DEPTH_ENV = ("XSGENT_MAX_BRANCH_DEPTH",)
MAX_IDLE_BRANCHES_ENV = ("XSGENT_MAX_IDLE_BRANCHES",)
BRANCH_MAX_TURNS_ENV = ("XSGENT_BRANCH_MAX_TURNS",)
BRANCH_TIMEOUT_ENV = ("XSGENT_BRANCH_TIMEOUT_SECONDS",)
BRANCH_MODEL_ENV = ("XSGENT_BRANCH_MODEL",)
BRANCH_REASONING_EFFORT_ENV = ("XSGENT_BRANCH_REASONING_EFFORT",)
BRANCH_DEFAULT_CONTEXT_ENV = ("XSGENT_BRANCH_DEFAULT_CONTEXT",)
BRANCH_INHERIT_MCP_ENV = ("XSGENT_BRANCH_INHERIT_MCP",)
BRANCH_ROUTER_ENABLED_ENV = ("XSGENT_BRANCH_ROUTER_ENABLED",)
BRANCH_ROUTER_MODEL_ENV = ("XSGENT_BRANCH_ROUTER_MODEL",)
BRANCH_ROUTER_EFFORT_ENV = ("XSGENT_BRANCH_ROUTER_EFFORT",)
BRANCH_MAX_ACTIVE_ROUTERS_ENV = ("XSGENT_BRANCH_MAX_ACTIVE_ROUTERS",)
BRANCH_ROUTER_DEBOUNCE_MS_ENV = ("XSGENT_BRANCH_ROUTER_DEBOUNCE_MS",)
BRANCH_PRUNE_POLICY_ENV = ("XSGENT_BRANCH_PRUNE_POLICY",)
BRANCH_VERIFIER_TIMEOUT_SECONDS_ENV = ("XSGENT_BRANCH_VERIFIER_TIMEOUT_SECONDS",)
BRANCH_VERIFIER_MAX_TURNS_ENV = ("XSGENT_BRANCH_VERIFIER_MAX_TURNS",)
BRANCH_VERIFIER_TOKEN_LIMIT_ENV = ("XSGENT_BRANCH_VERIFIER_TOKEN_LIMIT",)
BRANCH_REQUIRE_REVIEW_ITEMS_ENV = ("XSGENT_BRANCH_REQUIRE_REVIEW_ITEMS",)
BRANCH_REQUIRE_VERIFIER_CHECKS_ENV = ("XSGENT_BRANCH_REQUIRE_VERIFIER_CHECKS",)
BRANCH_BUDGET_MODE_ENV = ("XSGENT_BRANCH_BUDGET_MODE",)
FILE_HINT_MODE_ENV = ("XSGENT_FILE_HINT_MODE",)
READ_BUDGET_MODE_ENV = ("XSGENT_READ_BUDGET_MODE",)
REQUEST_GUARD_MODE_ENV = ("XSGENT_REQUEST_GUARD_MODE",)
CLAIM_GATE_MODE_ENV = ("XSGENT_CLAIM_GATE_MODE",)
EFFORT_POLICY_MODE_ENV = ("XSGENT_EFFORT_POLICY_MODE",)
BRANCH_BUDGET_EXTENSION_ENABLED_ENV = ("XSGENT_BRANCH_BUDGET_EXTENSION_ENABLED",)
BRANCH_BUDGET_EXTENSION_SECONDS_ENV = ("XSGENT_BRANCH_BUDGET_EXTENSION_SECONDS",)
BRANCH_BUDGET_HARD_CAP_SECONDS_ENV = ("XSGENT_BRANCH_BUDGET_HARD_CAP_SECONDS",)
REQUEST_GUARD_NO_PROGRESS_SECONDS_ENV = ("XSGENT_REQUEST_GUARD_NO_PROGRESS_SECONDS",)
REQUEST_GUARD_ABSOLUTE_CAP_SECONDS_ENV = ("XSGENT_REQUEST_GUARD_ABSOLUTE_CAP_SECONDS",)
WORKTREE_POST_APPLY_CMD_ENV = ("XSGENT_WORKTREE_POST_APPLY_CMD",)
MAX_PARALLEL_TOOLS_ENV = ("XSGENT_MAX_PARALLEL_TOOLS",)
STRUCTURED_MAX_ATTEMPTS_ENV = ("XSGENT_STRUCTURED_MAX_ATTEMPTS",)
MCP_STARTUP_GRACE_ENV = ("XSGENT_MCP_STARTUP_GRACE_SECONDS",)
WEB_SEARCH_PROVIDER_ENV = ("XSGENT_WEB_SEARCH_PROVIDER",)
WEB_SEARCH_API_KEY_ENV = ("XSGENT_WEB_SEARCH_API_KEY",)
WEB_SEARCH_SOURCE_ENV = ("XSGENT_WEB_SEARCH_SOURCE",)
WEB_SEARCH_BASE_URL_ENV = ("XSGENT_WEB_SEARCH_BASE_URL",)
WEB_SEARCH_FETCH_BASE_URL_ENV = ("XSGENT_WEB_SEARCH_FETCH_BASE_URL",)
DEEPSEEK_SEARCH_BASE_URL_ENV = ("DEEPSEEK_SEARCH_BASE_URL",)
WEB_SEARCH_MODEL_ENV = ("XSGENT_WEB_SEARCH_MODEL",)
WEB_SEARCH_MAX_TOKENS_ENV = ("XSGENT_WEB_SEARCH_MAX_TOKENS",)
WEB_SEARCH_MAX_USES_ENV = ("XSGENT_WEB_SEARCH_MAX_USES",)
WEB_SEARCH_MAX_RESULTS_ENV = ("XSGENT_WEB_SEARCH_MAX_RESULTS",)
WEB_SEARCH_MAX_QUERIES_ENV = ("XSGENT_WEB_SEARCH_MAX_QUERIES",)
WEB_SEARCH_RPS_ENV = ("XSGENT_WEB_SEARCH_REQUESTS_PER_SECOND",)
WEB_SEARCH_SEND_ORIGINAL_QUESTION_ENV = ("XSGENT_WEB_SEARCH_SEND_ORIGINAL_QUESTION",)
WEB_SEARCH_FETCH_ENV = ("XSGENT_WEB_SEARCH_FETCH",)
WEB_SEARCH_FETCH_MAX_CHARS_ENV = ("XSGENT_WEB_SEARCH_FETCH_MAX_CHARS",)
WEB_SEARCH_DIGEST_ENV = ("XSGENT_WEB_SEARCH_DIGEST",)
WEB_SEARCH_DIGEST_THRESHOLD_ENV = ("XSGENT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS",)
WEB_SEARCH_MAX_INFLIGHT_ASYNC_ENV = ("XSGENT_WEB_SEARCH_MAX_INFLIGHT_ASYNC",)
WEB_SEARCH_ENABLED_ENV = ("XSGENT_WEB_SEARCH_ENABLED",)
WEB_SEARCH_TIMEOUT_ENV = ("XSGENT_WEB_SEARCH_TIMEOUT_SECONDS",)
API_ENV = ("XSGENT_API",)
REASONING_EFFORT_ENV = ("XSGENT_REASONING_EFFORT",)

# 模型接口的形式：内核与会话始终用 OpenAI Chat Completions 的消息格式，其余几种在线上转换
API_KINDS = ("openai-chat", "openai-responses", "anthropic", "gemini")
DEFAULT_API_KIND = "openai-chat"
API_LABELS = {
    "openai-chat": "OpenAI Chat Completions",
    "openai-responses": "OpenAI Responses",
    "anthropic": "Anthropic Messages",
    "gemini": "Gemini API",
}
API_DEFAULT_BASE_URLS = {
    "openai-chat": "https://api.openai.com/v1",
    "openai-responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
# 顶层 base_url / api_key 就是这个隐含的来源；其余来源的模型写成 “<来源 id>/<模型 id>”
DEFAULT_PROVIDER_ID = "default"
PROXY_MODES = ("inherit", "custom", "direct")
ProxyMode = Literal["inherit", "custom", "direct"]
PROVIDER_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_PROVIDER_MODELS = 500
# 思考强度：None（界面上叫 auto）表示不发任何参数，由服务端决定
REASONING_EFFORTS = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)


class ConfigError(Exception):
    """配置缺失或无效时抛出的异常。"""


class ModelOption(BaseModel):
    """模型选择器的一项：实际模型 id、可读标签、可选说明与识图能力覆盖。"""

    model_config = ConfigDict(frozen=True)

    model: str
    label: str
    description: str = ""
    vision: bool | None = None  # None=跟随模型目录/启发式判断；True/False=显式指定


class McpServerConfig(BaseModel):
    """一个 MCP 服务器的配置：stdio（command）或 Streamable HTTP（url）二选一。

    密钥不直接写进配置：``env_vars`` 列出要从当前环境转发给 stdio 服务器的变量名，
    ``bearer_token_env_var`` 指定 HTTP 服务器的 Bearer token 所在的环境变量；
    两者都在连接时才读取。
    """

    model_config = ConfigDict(frozen=True)

    name: str
    command: str | None = None  # stdio：可执行文件
    args: tuple[str, ...] = ()  # stdio：参数
    env: tuple[tuple[str, str], ...] = ()  # stdio：额外环境变量（明文值）
    env_vars: tuple[str, ...] = ()  # stdio：从当前环境转发的变量名
    cwd: str | None = None  # stdio：工作目录；None 表示 xsgent 的工作目录
    url: str | None = None  # Streamable HTTP 端点
    headers: tuple[tuple[str, str], ...] = ()  # HTTP：额外请求头
    bearer_token_env_var: str | None = None  # HTTP：Authorization: Bearer $VAR
    enabled: bool = True
    trust: bool = False  # True：该服务器所有工具调用都不逐次审批
    trusted_tools: tuple[str, ...] = ()  # 不逐次审批的工具（原始工具名）
    read_only_tools: tuple[
        str, ...
    ] = ()  # 明确无副作用的只读工具（原始工具名），仅由配置或可信产品插件设置
    enabled_tools: tuple[str, ...] | None = None  # 只暴露这些工具；None 表示全部
    disabled_tools: tuple[str, ...] = ()  # 不暴露这些工具
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    tool_timeout_seconds: float = DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
    instructions: str | None = None  # 服务器就绪时注入系统提示词的使用说明
    # 以下几项只能由插件代码设置，配置文件不接受：
    # 按原始工具名追加到该工具 description 末尾的用法说明（参数细节放这里，不占系统提示词）
    tool_notes: tuple[tuple[str, str], ...] = ()
    bearer_token: SecretStr | None = None  # 插件从产品自己的配置里读到的 token
    source: str | None = None  # 贡献该服务器的插件名；None 表示用户手写

    @property
    def transport(self) -> str:
        """传输方式：``stdio`` 或 ``http``。"""
        return "http" if self.url is not None else "stdio"

    def describe_target(self) -> str:
        """给用户看的连接目标（不含环境变量与请求头的值）。"""
        if self.url is not None:
            return self.url
        return " ".join([self.command or "", *self.args]).strip()


class PluginConfig(BaseModel):
    """配置文件里的一个 [plugins.<名字>] 表：是否启用 + 交给插件自己校验的选项。"""

    model_config = ConfigDict(frozen=True)

    name: str
    enabled: bool = True
    options: dict[str, object] = {}
    project_workspace: str | None = None  # 项目级插件授权绑定的规范化工作区
    project_workspaces: tuple[str, ...] = ()  # 也可绑定多个工作区


class PermissionRuleConfig(BaseModel):
    """统一有序权限规则的一条：最后匹配胜（Last-Match-Wins）。"""

    model_config = ConfigDict(frozen=True)

    pattern: str  # fnmatch 模式，如 mcp__github__delete_*
    action: Literal["allow", "ask", "deny"]  # 命中后的审批动作
    modes: tuple[str, ...] = ()  # 生效模式；空=所有非 danger 模式，["*"]=含 danger


class PermissionsConfig(BaseModel):
    """config.toml 里 [[permissions.rules]] 的解析结果。"""

    model_config = ConfigDict(frozen=True)

    rules: tuple[PermissionRuleConfig, ...] = ()


class ModelPrice(BaseModel):
    """一个模型的每百万 Token 价格（用于折算对话费用）。"""

    model_config = ConfigDict(frozen=True)

    model: str
    input_per_million: float = 0.0  # 未命中缓存的输入价格
    output_per_million: float = 0.0  # 输出价格
    cached_input_per_million: float | None = None  # 命中缓存的输入价格；None 沿用输入价
    cache_write_per_million: float | None = None  # 写入前缀缓存的输入价格；None 表示未配置写价
    cache_write_5m_per_million: float | None = None  # 5 分钟 TTL 缓存写入价格
    cache_write_1h_per_million: float | None = None  # 1 小时 TTL 缓存写入价格
    currency: str = "USD"


class WebSearchConfig(BaseModel):
    """网页搜索工具配置：provider 决定调用哪个外部搜索 API。"""

    model_config = ConfigDict(frozen=True)

    provider: str = DEFAULT_WEB_SEARCH_PROVIDER
    api_key: SecretStr | None = None
    source: str | None = None
    base_url: str = ""
    fetch_base_url: str = ""
    model: str | None = None
    max_tokens: int = DEFAULT_WEB_SEARCH_MAX_TOKENS
    max_uses: int = DEFAULT_WEB_SEARCH_MAX_USES
    max_results: int = DEFAULT_WEB_SEARCH_MAX_RESULTS
    search_max_queries: int = DEFAULT_WEB_SEARCH_MAX_QUERIES
    timeout_seconds: float = DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS
    requests_per_second: int = DEFAULT_WEB_SEARCH_RPS
    send_original_question: bool = False
    fetch: bool = True
    fetch_max_chars: int = DEFAULT_WEB_SEARCH_FETCH_MAX_CHARS
    digest: bool = True
    digest_threshold_chars: int = DEFAULT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS
    max_inflight_async: int = DEFAULT_WEB_SEARCH_MAX_INFLIGHT_ASYNC
    enabled: bool | None = None


class AuxModelsConfig(BaseModel):
    """辅助任务模型配置：按任务指定独立的小/快模型，未配置时跟随主模型或旧字段。"""

    model_config = ConfigDict(frozen=True)

    title: str | None = None
    suggest: str | None = None
    compaction: str | None = None
    judge: str | None = None
    instructions_clean: str | None = None
    web_digest: str | None = None
    auto_review: str | None = None


AUTO_REVIEW_DEFAULT_TIMEOUT_SECONDS = 15.0
AUTO_REVIEW_TIMEOUT_MIN_SECONDS = 1.0
AUTO_REVIEW_TIMEOUT_MAX_SECONDS = 60.0


class AutoReviewConfig(BaseModel):
    """实验性 auto 预设的 LLM 评审器配置（默认关闭）。"""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    timeout_seconds: float = AUTO_REVIEW_DEFAULT_TIMEOUT_SECONDS


class ProviderConfig(BaseModel):
    """一个模型来源：地址、密钥、接口形式与它提供的模型。"""

    model_config = ConfigDict(frozen=True)

    id: str  # 模型全名里的前缀，小写字母、数字、连字符、下划线
    name: str = ""  # 显示名；空则用 id
    api: str = DEFAULT_API_KIND  # 接口形式，API_KINDS 之一
    base_url: str
    api_key: SecretStr | None = None
    api_key_env: str | None = None  # 有值时优先从这个环境变量取密钥
    models: tuple[str, ...] = ()  # 手动指定的模型；空表示用接口返回的全部
    max_output_tokens: int | None = None  # 单次回复的输出上限（Anthropic 必填，默认 8192）
    reasoning_off_value: str | None = None  # off 档位发送的 API 参数值；"omit" 表示省略字段
    proxy_mode: ProxyMode = "inherit"  # inherit=跟随全局；custom=自定义代理；direct=直连不使用代理
    proxy: str | None = None  # proxy_mode=="custom" 时的代理地址
    enabled: bool = True
    source: str = "ui"  # "config"：写在 config.toml 里，界面只读；"ui"：设置界面管理

    @property
    def label(self) -> str:
        return self.name or self.id

    @property
    def has_key(self) -> bool:
        return bool(self.api_key_env) or bool(
            self.api_key is not None and self.api_key.get_secret_value()
        )


ORCHESTRATION_MODES: tuple[str, ...] = (
    "direct",
    "planner_executor",
    "parallel_investigation",
    "rigorous_review",
)


class RoleBinding(BaseModel):
    """角色编排中的单角色模型与推理强度绑定。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    model_ref: str = Field(min_length=1)
    effort: str | None = None


class OrchestrationConfig(BaseModel):
    """0043 §9.3/9.4 可选角色编排预设（默认 direct，绝不隐式切换付费模型）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    mode: Literal["direct", "planner_executor", "parallel_investigation", "rigorous_review"] = (
        "direct"
    )
    planner: RoleBinding | None = None
    executor: RoleBinding | None = None
    reviewer: RoleBinding | None = None
    plan_confirmation: Literal["explicit"] = "explicit"
    replan_limit: int = Field(default=1, ge=0, le=5, strict=True)


def parse_orchestration(raw: object) -> OrchestrationConfig:
    if raw is None:
        return OrchestrationConfig()
    if isinstance(raw, str):
        mode = raw.strip().lower()
        if mode not in ORCHESTRATION_MODES:
            raise ConfigError(f"orchestration.mode 不合法：{raw!r}")
        return OrchestrationConfig(mode=mode)  # type: ignore[arg-type]
    if not isinstance(raw, Mapping):
        raise ConfigError("orchestration 必须为 TOML table 或预设名")
    payload = dict(raw)
    if "mode" in payload and isinstance(payload["mode"], str):
        payload["mode"] = payload["mode"].strip().lower()
    for role in ("planner", "executor", "reviewer"):
        val = payload.get(role)
        if val is None or val == "":
            payload[role] = None
        elif isinstance(val, Mapping):
            role_d = dict(val)
            if "effort" in role_d and isinstance(role_d["effort"], str):
                eff = role_d["effort"].strip().lower()
                role_d["effort"] = normalize_reasoning_effort(eff) if eff else None
            payload[role] = role_d
    try:
        return OrchestrationConfig.model_validate(payload)
    except ValueError as exc:
        raise ConfigError(f"orchestration 配置非法：{exc}") from exc


class ModelContextProfile(BaseModel):
    """每个模型路由的显式上下文额度及比例覆盖。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    window_tokens: int | None = Field(default=None, ge=4096, strict=True)
    ratios: ContextRatioProfile | None = None


def _parse_ratio_profile(raw: object) -> ContextRatioProfile | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError("context_ratio_profile 必须为 TOML table")
    values = dict(raw)
    for field in ("phase_early_pct", "ordinary_early_pct"):
        if values.get(field) is False:
            values[field] = None
    try:
        profile = ContextRatioProfile(**values)
        validate_ratio_profile(profile)
    except (TypeError, ContextPolicyError) as exc:
        raise ConfigError(f"上下文比例配置非法：{exc}") from exc
    return profile


def parse_model_context_profiles(raw: object) -> dict[str, ModelContextProfile]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError("model_context_profiles 必须为 TOML table")
    profiles: dict[str, ModelContextProfile] = {}
    for name, values in raw.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(values, Mapping):
            raise ConfigError("model_context_profiles 的模型名/配置非法")
        try:
            payload = dict(values)
            payload["ratios"] = _parse_ratio_profile(payload.get("ratios"))
            profiles[name] = ModelContextProfile.model_validate(payload)
        except ValueError as exc:
            raise ConfigError(f"model_context_profiles.{name} 配置非法：{exc}") from exc
    return profiles


class PrivacyProxySettings(BaseModel):
    """运行时 LLM 隐私脱敏代理配置（设计 0047：默认关闭，绝不因升级自动开启）。"""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    profile: Literal["standard", "strict"] = "strict"
    mask_secrets: bool = True
    mask_project_titles: bool = False
    mask_workspaces: bool = True
    mask_paths: bool = True
    mask_emails: bool = True
    mask_urls: bool = True
    mask_hosts: bool = True
    mask_ips: bool = True
    mask_private_ipv4: bool | None = False
    mask_private_ipv6: bool | None = False
    mask_link_local: bool | None = None
    mask_cgnat: bool | None = None
    mask_macs: bool | None = None
    mask_ssh_identities: bool | None = None
    mask_labeled_pii: bool = True
    preserve_url_structure: bool = True
    mask_custom_terms: bool = True
    providers: list[str] = Field(default_factory=list)
    keep_safe_stats: bool = True
    rehydrate_display_stream: bool = True

    @model_validator(mode="before")
    @classmethod
    def _preserve_legacy_policy(cls, value: Any) -> Any:
        # Existing installations explicitly using all-IP masking must not be
        # weakened silently. New settings can preserve RFC1918 and IPv6 ULA.
        if isinstance(value, dict) and (
            value.get("mask_ips") is True or value.get("enabled") is True
        ):
            value = dict(value)
            value.setdefault("mask_private_ipv4", None)
            value.setdefault("mask_private_ipv6", None)
            value.setdefault("mask_project_titles", True)
        return value

    @model_validator(mode="after")
    def _enforce_l1_secrets(self) -> PrivacyProxySettings:
        # L1 凭据不可关闭
        self.mask_secrets = True
        self.providers = [str(p).strip() for p in self.providers if str(p).strip()]
        return self


def parse_privacy_proxy(raw: object) -> PrivacyProxySettings:
    """解析 config.toml 中的 ``[privacy_proxy]`` 表；缺省时返回默认关闭配置。"""
    if raw is None:
        return PrivacyProxySettings()
    if not isinstance(raw, dict):
        raise ConfigError("privacy_proxy 必须为 TOML table")
    try:
        return PrivacyProxySettings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"privacy_proxy 配置非法：{exc}") from exc


class Settings(BaseModel):
    """最终交给 LLM 使用的配置；继承 BaseModel 后字段会在创建时自动校验。"""

    model_config = ConfigDict(frozen=True)  # 创建后不允许再修改字段

    api_key: SecretStr  # 用 SecretStr 包住密钥：打印/日志里只会显示星号；只配了其他来源时为空
    api_key_name: str = ""
    base_url: str = DEFAULT_BASE_URL  # 接口地址，默认值是上面的常量
    api: str = DEFAULT_API_KIND  # 默认来源（上面两项）的接口形式
    providers: tuple[ProviderConfig, ...] = ()  # 其余模型来源（config.toml 与设置界面）
    reasoning_effort: str | None = None  # 思考强度；None 表示不发参数
    reasoning_off_value: str | None = None  # 默认来源 off 档位的 API 参数值；"omit" 表示省略
    proxy: str | None = None  # 未指定时由 SDK 读取系统代理
    model: str = DEFAULT_MODEL  # 模型名，默认值是上面的常量
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS  # 上下文预算（模型未上报窗口时的兜底）
    max_context_tokens_explicit: bool = False  # True 表示用户显式指定，不跟随模型目录窗口覆盖
    context_ratio_profile: ContextRatioProfile | None = None  # None 保持旧提前压缩规则
    model_context_profiles: dict[str, ModelContextProfile] = Field(default_factory=dict)
    orchestration: OrchestrationConfig = Field(default_factory=OrchestrationConfig)
    privacy_proxy: PrivacyProxySettings = Field(default_factory=PrivacyProxySettings)
    compact_keep_tokens: int = DEFAULT_COMPACT_KEEP_TOKENS  # 压缩保留原文量（显式配置时使用）
    compact_keep_tokens_explicit: bool = False  # True 表示用户显式指定，否则按模型上下文比例计算
    goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS  # 单个目标最多自动推进轮数
    max_turns: int = DEFAULT_MAX_TURNS  # 单个回合内最多请求模型多少次
    subagent_max_turns: int = DEFAULT_SUBAGENT_MAX_TURNS  # 一次性子代理单回合最大请求次数
    llm_max_retries: int = DEFAULT_LLM_MAX_RETRIES  # 模型请求自动重试次数
    llm_timeout_seconds: int = DEFAULT_LLM_TIMEOUT_SECONDS  # 单次模型请求超时（秒）
    command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SECONDS  # run_command 默认超时（秒）
    aux_models: AuxModelsConfig = AuxModelsConfig()  # 辅助任务模型统一配置
    additional_dirs: tuple[Path, ...] = ()  # 额外加入工作区的本地目录（workspace-write 可写）
    judge_model: str | None = None  # /goal 评估器用的模型；None 表示用主模型（兼容旧字段）
    # 项目指令（AGENTS.md 等）估算超过这么多 tokens 时先经模型清洗再注入；None 表示关闭
    instructions_clean_threshold: int | None = DEFAULT_INSTRUCTIONS_CLEAN_THRESHOLD
    instructions_clean_model: str | None = None  # 清洗用的模型；None 表示跟随主模型（兼容旧字段）
    suggest_next: bool = True  # TUI/Web：每次回答后生成下一问建议
    suggest_count: int = DEFAULT_SUGGEST_COUNT  # 每次生成几条下一问建议（1-5）
    animate_status: bool = True  # TUI：活动状态栏动画；关闭后只显示静态符号
    checkpoints: bool = True  # 回合开始前打 git 检查点（/rewind）；XSGENT_CHECKPOINTS=0 关闭
    max_subagent_depth: int = DEFAULT_MAX_SUBAGENT_DEPTH  # 子代理最大嵌套深度
    max_active_subagents: int = DEFAULT_MAX_ACTIVE_SUBAGENTS  # 同时活跃的子代理上限
    subagent_timeout_seconds: int = DEFAULT_SUBAGENT_TIMEOUT_SECONDS  # 单次子代理超时（秒）
    subagent_model: str | None = None  # 子代理默认模型；None 继承父会话模型
    subagent_reasoning_effort: str | None = None  # 子代理默认思考强度；None 继承父会话
    subagent_inherit_mcp: bool = DEFAULT_SUBAGENT_INHERIT_MCP  # 子代理默认是否继承外部 MCP 工具
    max_active_branches: int = DEFAULT_MAX_ACTIVE_BRANCHES  # 同时活跃的工作分支槽位上限
    max_branch_depth: int = DEFAULT_MAX_BRANCH_DEPTH  # 最大嵌套切枝深度
    max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES  # 零 token idle 分支 LRU 上限
    branch_max_turns: int = DEFAULT_SUBAGENT_MAX_TURNS  # 单分支单轮最大步数
    branch_timeout_seconds: int = DEFAULT_SUBAGENT_TIMEOUT_SECONDS  # 单分支默认超时（秒）
    branch_model: str | None = None  # 分支默认模型；None 继承父会话
    branch_reasoning_effort: str | None = None  # 分支默认思考强度；None 继承父会话
    branch_default_context: str = DEFAULT_BRANCH_DEFAULT_CONTEXT  # 新建分支默认记忆起点
    branch_inherit_mcp: bool = DEFAULT_SUBAGENT_INHERIT_MCP  # 分支默认是否继承外部 MCP
    branch_router_enabled: bool = DEFAULT_BRANCH_ROUTER_ENABLED  # 是否启用异步决策分叉
    branch_router_model: str | None = None  # 路由分叉模型；None 复用主模型
    branch_router_effort: str | None = DEFAULT_BRANCH_ROUTER_EFFORT  # 路由分叉思考强度
    branch_max_active_routers: int = DEFAULT_BRANCH_MAX_ACTIVE_ROUTERS  # 路由分叉独立并发槽位
    branch_router_debounce_ms: int = DEFAULT_BRANCH_ROUTER_DEBOUNCE_MS  # 普通信号合并窗口（ms）
    branch_prune_policy: str = DEFAULT_BRANCH_PRUNE_POLICY  # 证伪剪枝策略
    # verifier 单轮超时（秒）
    branch_verifier_timeout_seconds: int = DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS
    # verifier 单轮最大步数
    branch_verifier_max_turns: int = DEFAULT_BRANCH_VERIFIER_MAX_TURNS
    # verifier 单轮 token 上限（None 关闭）
    branch_verifier_token_limit: int | None = DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT
    # 定义验收条目的分支是否强制逐条举证
    branch_require_review_items: bool = DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS
    branch_require_verifier_checks: bool = DEFAULT_BRANCH_REQUIRE_VERIFIER_CHECKS
    # 设计 0030：执行策略开关（off/observe/enforce，默认分级稳健策略）
    branch_budget_mode: str = DEFAULT_BRANCH_BUDGET_MODE
    file_hint_mode: str = DEFAULT_FILE_HINT_MODE
    read_budget_mode: str = DEFAULT_READ_BUDGET_MODE
    request_guard_mode: str = DEFAULT_REQUEST_GUARD_MODE
    claim_gate_mode: str = DEFAULT_CLAIM_GATE_MODE
    effort_policy_mode: str = DEFAULT_EFFORT_POLICY_MODE
    branch_budget_extension_enabled: bool = False  # 仅显式启用时才允许一次续期
    branch_budget_extension_seconds: int = DEFAULT_BRANCH_BUDGET_EXTENSION_SECONDS
    branch_budget_hard_cap_seconds: int = DEFAULT_BRANCH_BUDGET_HARD_CAP_SECONDS
    request_guard_no_progress_seconds: float = DEFAULT_REQUEST_GUARD_NO_PROGRESS_SECONDS
    request_guard_absolute_cap_seconds: float = DEFAULT_REQUEST_GUARD_ABSOLUTE_CAP_SECONDS
    # worktree_apply 后组合验证命令
    worktree_post_apply_cmd: str | None = DEFAULT_WORKTREE_POST_APPLY_CMD
    max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS  # 并发只读工具上限（信号量）
    defer_builtin_tools: bool = True  # 按需延迟暴露低频内置与空闲控制面工具
    tool_exposure_profile: Literal["full", "compact"] = "full"
    deferred_tool_groups: tuple[str, ...] = ()  # 按组试验延迟暴露（空=旧策略）
    structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS  # 结构化输出最多尝试次数
    pricing: tuple[ModelPrice, ...] = ()  # 配置的模型价格（按模型名排序）
    web_search: WebSearchConfig | None = None  # 联网搜索配置；None 表示不注册 web_search
    auto_review: AutoReviewConfig = AutoReviewConfig()  # 实验性 auto 预设的 LLM 评审器
    media: MediaSettings = MediaSettings()  # 图像附件缩放、配额与非视觉模型策略
    agent_name: str = DEFAULT_AGENT_NAME  # 助手的显示名称
    user_name: str = DEFAULT_USER_NAME  # 用户的显示名称
    model_picker: tuple[ModelOption, ...] = ()  # 配置的模型选择器选项（按顺序）
    mcp_servers: tuple[McpServerConfig, ...] = ()  # 配置的 MCP 服务器（按名字排序）
    mcp_startup_grace_seconds: float = DEFAULT_MCP_STARTUP_GRACE_SECONDS  # 首轮等待 MCP 就绪宽限
    plugins: tuple[PluginConfig, ...] = ()  # 配置里启用/禁用的插件（按名字排序）
    permissions: PermissionsConfig = PermissionsConfig()  # 统一有序权限规则


class RuntimePolicy(BaseModel):
    """不可变执行策略快照（设计 0030 §3.2）：活动 run 不热切换。"""

    model_config = ConfigDict(frozen=True)

    branch_budget_mode: str = DEFAULT_BRANCH_BUDGET_MODE
    file_hint_mode: str = DEFAULT_FILE_HINT_MODE
    read_budget_mode: str = DEFAULT_READ_BUDGET_MODE
    request_guard_mode: str = DEFAULT_REQUEST_GUARD_MODE
    claim_gate_mode: str = DEFAULT_CLAIM_GATE_MODE
    effort_policy_mode: str = DEFAULT_EFFORT_POLICY_MODE
    branch_budget_extension_enabled: bool = False
    branch_budget_extension_seconds: int = DEFAULT_BRANCH_BUDGET_EXTENSION_SECONDS
    branch_budget_hard_cap_seconds: int = DEFAULT_BRANCH_BUDGET_HARD_CAP_SECONDS
    request_guard_no_progress_seconds: float = DEFAULT_REQUEST_GUARD_NO_PROGRESS_SECONDS
    request_guard_absolute_cap_seconds: float = DEFAULT_REQUEST_GUARD_ABSOLUTE_CAP_SECONDS
    policy_version: int = 1

    def mode(self, name: str) -> str:
        """按字段名读取策略模式（off/observe/enforce）。"""
        value = str(getattr(self, name, DEFAULT_POLICY_MODE) or DEFAULT_POLICY_MODE)
        return value if value in POLICY_MODES else DEFAULT_POLICY_MODE


def policy_from_settings(settings: Settings) -> RuntimePolicy:
    """从已校验配置构造不可变策略快照（L3 在回合开始时调用）。"""
    return RuntimePolicy(
        branch_budget_mode=settings.branch_budget_mode,
        file_hint_mode=settings.file_hint_mode,
        read_budget_mode=settings.read_budget_mode,
        request_guard_mode=settings.request_guard_mode,
        claim_gate_mode=settings.claim_gate_mode,
        effort_policy_mode=settings.effort_policy_mode,
        branch_budget_extension_enabled=settings.branch_budget_extension_enabled,
        branch_budget_extension_seconds=settings.branch_budget_extension_seconds,
        branch_budget_hard_cap_seconds=settings.branch_budget_hard_cap_seconds,
        request_guard_no_progress_seconds=settings.request_guard_no_progress_seconds,
        request_guard_absolute_cap_seconds=settings.request_guard_absolute_cap_seconds,
    )


def normalize_suggest_count(value: object) -> int:
    """把下一问建议条数限制在 1-5；无法解析时用默认值。"""
    if isinstance(value, bool):
        return DEFAULT_SUGGEST_COUNT
    try:
        count = int(str(value))
    except ValueError:
        return DEFAULT_SUGGEST_COUNT
    return min(max(count, SUGGEST_COUNT_MIN), SUGGEST_COUNT_MAX)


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
        raise ConfigError("配置文件中的 model_picker 必须是 [[model_picker]] 表数组")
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
        raw_vision = item.get("vision")
        if raw_vision is None:
            vision: bool | None = None
        elif isinstance(raw_vision, bool):
            vision = raw_vision
        else:
            raise ConfigError(f"{prefix}的 vision 必须是 true 或 false")
        options.append(
            ModelOption(model=model, label=label, description=description, vision=vision)
        )
    return tuple(options)


def _mcp_str(item: Mapping[str, object], key: str, prefix: str) -> str | None:
    """取 MCP 配置里的可选非空字符串。"""
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{prefix}的 {key} 必须是非空字符串")
    return value.strip()


def _mcp_str_list(item: Mapping[str, object], key: str, prefix: str) -> tuple[str, ...] | None:
    """取 MCP 配置里的字符串数组；未配置返回 None。"""
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{prefix}的 {key} 必须是字符串数组")
    return tuple(value)


def _mcp_str_table(
    item: Mapping[str, object], key: str, prefix: str
) -> tuple[tuple[str, str], ...]:
    """取 MCP 配置里的字符串表（env / headers），按键排序。"""
    value = item.get(key)
    if value is None:
        return ()
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ConfigError(f"{prefix}的 {key} 必须是“字符串 = 字符串”的表")
    return tuple(sorted(value.items()))


def _mcp_timeout(item: Mapping[str, object], key: str, prefix: str, default: float) -> float:
    """取 MCP 配置里的正数超时（秒）。"""
    value = item.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"{prefix}的 {key} 必须是正数（秒）")
    return float(value)


_MCP_KNOWN_KEYS = frozenset(
    {
        "command",
        "args",
        "env",
        "env_vars",
        "cwd",
        "url",
        "headers",
        "bearer_token_env_var",
        "enabled",
        "trust",
        "trusted_tools",
        "read_only_tools",
        "enabled_tools",
        "disabled_tools",
        "startup_timeout_seconds",
        "tool_timeout_seconds",
        "instructions",
    }
)


def _parse_mcp_servers(file_cfg: Mapping[str, object]) -> tuple[McpServerConfig, ...]:
    """解析配置文件里的 [mcp_servers.<名字>] 表。"""
    raw = file_cfg.get("mcp_servers")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("配置文件中的 mcp_servers 必须是表（用 [mcp_servers.<名字>] 定义）")
    servers: list[McpServerConfig] = []
    for name in sorted(raw):
        item = raw[name]
        prefix = f"mcp_servers.{name} "
        if not MCP_SERVER_NAME_PATTERN.fullmatch(name):
            raise ConfigError(
                f"MCP 服务器名 {name!r} 不合法：只能包含字母、数字、_ 和 -，最长 32 个字符"
            )
        if not isinstance(item, dict):
            raise ConfigError(f"{prefix}必须是表")
        unknown = sorted(set(item) - _MCP_KNOWN_KEYS)
        if unknown:
            raise ConfigError(f"{prefix}有未知配置项：{'、'.join(unknown)}")
        command = _mcp_str(item, "command", prefix)
        url = _mcp_str(item, "url", prefix)
        if (command is None) == (url is None):
            raise ConfigError(f"{prefix}必须且只能配置 command（stdio）或 url（HTTP）之一")
        if url is not None and not url.startswith(("http://", "https://")):
            raise ConfigError(f"{prefix}的 url 必须以 http:// 或 https:// 开头")
        stdio_only = ("args", "env", "env_vars", "cwd")
        http_only = ("headers", "bearer_token_env_var")
        wrong = [k for k in (stdio_only if url is not None else http_only) if k in item]
        if wrong:
            kind = "HTTP" if url is not None else "stdio"
            raise ConfigError(f"{prefix}是 {kind} 服务器，不支持：{'、'.join(wrong)}")
        flags: dict[str, bool] = {}
        for key, default in (("enabled", True), ("trust", False)):
            value = item.get(key, default)
            if not isinstance(value, bool):
                raise ConfigError(f"{prefix}的 {key} 必须是 true 或 false")
            flags[key] = value
        servers.append(
            McpServerConfig(
                name=name,
                command=command,
                args=_mcp_str_list(item, "args", prefix) or (),
                env=_mcp_str_table(item, "env", prefix),
                env_vars=_mcp_str_list(item, "env_vars", prefix) or (),
                cwd=_mcp_str(item, "cwd", prefix),
                url=url,
                headers=_mcp_str_table(item, "headers", prefix),
                bearer_token_env_var=_mcp_str(item, "bearer_token_env_var", prefix),
                enabled=flags["enabled"],
                trust=flags["trust"],
                trusted_tools=_mcp_str_list(item, "trusted_tools", prefix) or (),
                read_only_tools=_mcp_str_list(item, "read_only_tools", prefix) or (),
                enabled_tools=_mcp_str_list(item, "enabled_tools", prefix),
                disabled_tools=_mcp_str_list(item, "disabled_tools", prefix) or (),
                startup_timeout_seconds=_mcp_timeout(
                    item,
                    "startup_timeout_seconds",
                    prefix,
                    DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS,
                ),
                tool_timeout_seconds=_mcp_timeout(
                    item, "tool_timeout_seconds", prefix, DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
                ),
                instructions=_mcp_str(item, "instructions", prefix),
            )
        )
    return tuple(servers)


_PERMISSION_ACTIONS = frozenset({"allow", "ask", "deny"})
_PERMISSION_MODES = frozenset({"read-only", "workspace-write", "danger-full-access", "*"})
_PERMISSION_CONFIG_KEYS = frozenset({"rules"})
_PERMISSION_RULE_KEYS = frozenset({"pattern", "action", "modes"})


def _parse_permissions(file_cfg: Mapping[str, object]) -> PermissionsConfig:
    """解析 [[permissions.rules]]：有序规则表，最后匹配胜。"""
    raw = file_cfg.get("permissions")
    if raw is None:
        return PermissionsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("配置文件中的 permissions 必须是表（用 [[permissions.rules]] 定义）")
    unknown = sorted(set(raw) - _PERMISSION_CONFIG_KEYS)
    if unknown:
        raise ConfigError(f"permissions 有未知配置项：{'、'.join(unknown)}")
    raw_rules = raw.get("rules")
    if raw_rules is None:
        return PermissionsConfig()
    if not isinstance(raw_rules, list):
        raise ConfigError("permissions.rules 必须是 [[permissions.rules]] 表数组")
    rules: list[PermissionRuleConfig] = []
    for index, item in enumerate(raw_rules, start=1):
        prefix = f"permissions.rules 第 {index} 项"
        if not isinstance(item, dict):
            raise ConfigError(f"{prefix}必须是表（用 [[permissions.rules]] 定义）")
        unknown = sorted(set(item) - _PERMISSION_RULE_KEYS)
        if unknown:
            raise ConfigError(f"{prefix}有未知配置项：{'、'.join(unknown)}")
        raw_pattern = item.get("pattern")
        if not isinstance(raw_pattern, str) or not raw_pattern.strip():
            raise ConfigError(f"{prefix}的 pattern 必须是非空字符串")
        pattern = raw_pattern.strip()
        raw_action = item.get("action")
        if not isinstance(raw_action, str) or raw_action.strip().lower() not in _PERMISSION_ACTIONS:
            raise ConfigError(f"{prefix}的 action 只能是 allow / ask / deny")
        action = raw_action.strip().lower()
        raw_modes = item.get("modes", ())
        if isinstance(raw_modes, str) or not isinstance(raw_modes, (list, tuple)):
            raise ConfigError(f'{prefix}的 modes 必须是字符串数组，如 ["workspace-write"]')
        modes: list[str] = []
        for raw_mode in raw_modes:
            if not isinstance(raw_mode, str):
                raise ConfigError(f"{prefix}的 modes 只能包含字符串")
            mode = raw_mode.strip().lower()
            if mode not in _PERMISSION_MODES:
                raise ConfigError(
                    f"{prefix}的 modes 含未知模式 {raw_mode!r}（可选："
                    "read-only、workspace-write、danger-full-access、*）"
                )
            modes.append(mode)
        rules.append(
            PermissionRuleConfig(
                pattern=pattern,
                action=action,  # type: ignore[arg-type]
                modes=tuple(modes),
            )
        )
    return PermissionsConfig(rules=tuple(rules))


def _parse_plugins(file_cfg: Mapping[str, object]) -> tuple[PluginConfig, ...]:
    """解析 [plugins.<名字>]：只校验名字与 enabled，其余选项交给插件自己校验。"""
    raw = file_cfg.get("plugins")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("配置文件中的 plugins 必须是表（用 [plugins.<名字>] 定义）")
    plugins: list[PluginConfig] = []
    for name in sorted(raw):
        item = raw[name]
        if not MCP_SERVER_NAME_PATTERN.fullmatch(name):
            raise ConfigError(f"插件名 {name!r} 不合法：只能包含字母、数字、_ 和 -，最长 32 个字符")
        if not isinstance(item, dict):
            raise ConfigError(f"plugins.{name} 必须是表")
        options = dict(item)
        enabled = options.pop("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"plugins.{name} 的 enabled 必须是 true 或 false")
        plugins.append(PluginConfig(name=name, enabled=enabled, options=options))
    return tuple(plugins)


def find_model_price(settings: Settings, model: str) -> ModelPrice | None:
    """按模型名查价格配置；没有配置时返回 None（不猜价格）。

    其他来源的模型先按全名（``来源/模型``）找，找不到再按模型 id 找。
    """
    for name in dict.fromkeys((model, resolve_model(settings, model).model)):
        for price in settings.pricing:
            if price.model == name:
                return price
    return None


def _pricing_number(
    item: Mapping[str, object], prefix: str, key: str, *, required: bool
) -> float | None:
    value = item.get(key)
    if value is None:
        if required:
            raise ConfigError(f"{prefix}缺少 {key}")
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(float(value))
        or value < 0
    ):
        raise ConfigError(f"{prefix}的 {key} 必须是非负有限数字")
    return float(value)


def _parse_pricing(file_cfg: Mapping[str, object]) -> tuple[ModelPrice, ...]:
    """解析 [pricing] 表：键是模型名，值是每百万 Token 价格。"""
    raw = file_cfg.get("pricing")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("配置文件中的 pricing 必须是表（用 [pricing] 下按模型名配置）")
    allowed = {
        "input_per_million",
        "output_per_million",
        "cached_input_per_million",
        "cache_write_per_million",
        "cache_write_5m_per_million",
        "cache_write_1h_per_million",
        "currency",
    }
    prices: list[ModelPrice] = []
    for name in sorted(raw):
        item = raw[name]
        prefix = f"pricing.{name} "
        if not isinstance(item, dict):
            raise ConfigError(f"{prefix}必须是表")
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise ConfigError(f"{prefix}有未知配置项：{'、'.join(unknown)}")
        try:
            model = normalize_model_name(name, f"{prefix}的模型名")
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        input_price = _pricing_number(item, prefix, "input_per_million", required=True)
        output_price = _pricing_number(item, prefix, "output_per_million", required=True)
        assert input_price is not None and output_price is not None
        cached_price = _pricing_number(item, prefix, "cached_input_per_million", required=False)
        write_price = _pricing_number(item, prefix, "cache_write_per_million", required=False)
        write_5m_price = _pricing_number(item, prefix, "cache_write_5m_per_million", required=False)
        write_1h_price = _pricing_number(item, prefix, "cache_write_1h_per_million", required=False)
        currency = item.get("currency", "USD")
        if not isinstance(currency, str) or not currency.strip():
            raise ConfigError(f"{prefix}的 currency 必须是非空字符串")
        prices.append(
            ModelPrice(
                model=model,
                input_per_million=input_price,
                output_per_million=output_price,
                cached_input_per_million=cached_price,
                cache_write_per_million=write_price,
                cache_write_5m_per_million=write_5m_price,
                cache_write_1h_per_million=write_1h_price,
                currency=currency.strip(),
            )
        )
    return tuple(prices)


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


# ---- 模型来源 ---------------------------------------------------------------------


def normalize_base_url(value: str, field_name: str = "API 地址") -> str:
    """校验接口地址：http(s)、有主机名、不带账号与查询串；去掉末尾的斜杠。"""
    cleaned = value.strip()
    error = f"{field_name}必须是有效的 http:// 或 https:// 地址"
    try:
        parsed = urlsplit(cleaned)
        valid = (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and parsed.port != 0
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
            and not any(char.isspace() or ord(char) < 32 for char in cleaned)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(error)
    return cleaned.rstrip("/")


def normalize_reasoning_effort(value: object) -> str | None:
    """思考强度：空、auto、default 都表示不发参数（None）；其余必须是已知档位。"""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("", "auto", "default"):
        return None
    if text == "none":
        return "off"
    if text not in REASONING_EFFORTS:
        raise ValueError(f"思考强度只能是 auto 或 {' / '.join(REASONING_EFFORTS)}，收到：{value}")
    return text


def normalize_proxy_url(value: str, label: str = "代理地址") -> str:
    """校验 HTTP(S)/SOCKS5 代理地址。"""
    cleaned = value.strip()
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in ("http", "https", "socks5", "socks5h")
        or not parsed.hostname
        or parsed.port == 0
        or parsed.query
        or parsed.fragment
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
        or parsed.path not in ("", "/")
    ):
        raise ValueError(f"{label}不合法，请输入有效的 HTTP(S) 或 SOCKS5 代理地址：{cleaned}")
    return cleaned


def resolve_provider_proxy(settings: Settings, provider: ProviderConfig) -> tuple[str | None, bool]:
    """解析该来源实际生效的 (proxy_url, trust_env)。

    - direct：不使用全局或系统代理（trust_env=False）
    - custom：使用该来源独立配置的代理地址
    - inherit：跟随全局 settings.proxy（未设则交由系统环境变量代理）
    """
    if provider.proxy_mode == "direct":
        return None, False
    if provider.proxy_mode == "custom":
        return provider.proxy, True
    return settings.proxy, True


def build_provider(data: Mapping[str, object], *, source: str = "ui") -> ProviderConfig:
    """把一条来源配置（config.toml 的表、providers.json 的一项、界面表单）校验成对象。

    不合法时抛 ValueError，文字直接给用户看。
    """
    raw_id = data.get("id")
    provider_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if not PROVIDER_ID_PATTERN.match(provider_id):
        raise ValueError(
            f"来源 id“{provider_id}”不合法：只能用小写字母、数字、连字符和下划线，最长 32 个字符"
        )
    if provider_id == DEFAULT_PROVIDER_ID:
        raise ValueError(f"“{DEFAULT_PROVIDER_ID}”是顶层配置那个来源的名字，请换一个 id")
    prefix = f"来源 {provider_id} 的"

    def text(key: str) -> str:
        value = data.get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{prefix} {key} 必须是字符串")
        return value.strip()

    api = text("api") or DEFAULT_API_KIND
    if api not in API_KINDS:
        raise ValueError(f"{prefix} api 只能是 {' / '.join(API_KINDS)}，收到：{api}")
    base_url = normalize_base_url(text("base_url") or API_DEFAULT_BASE_URLS[api], f"{prefix}地址")
    key_env = text("api_key_env")
    if key_env and not _ENV_NAME_PATTERN.match(key_env):
        raise ValueError(f"{prefix} api_key_env 不是合法的环境变量名：{key_env}")
    raw_key = data.get("api_key")
    if isinstance(raw_key, SecretStr):
        raw_key = raw_key.get_secret_value()
    if raw_key is not None and not isinstance(raw_key, str):
        raise ValueError(f"{prefix} api_key 必须是字符串")
    raw_models = data.get("models") or ()
    if isinstance(raw_models, str):  # 界面里一行一个，也认逗号
        raw_models = [part for part in re.split(r"[\n,]", raw_models)]
    if not isinstance(raw_models, (list, tuple)):
        raise ValueError(f"{prefix} models 必须是模型名列表")
    models: list[str] = []
    for item in raw_models:
        if not isinstance(item, str):
            raise ValueError(f"{prefix} models 必须是模型名列表")
        if item.strip():
            name = normalize_model_name(item, f"{prefix}模型名")
            if name not in models:
                models.append(name)
    if len(models) > MAX_PROVIDER_MODELS:
        raise ValueError(f"{prefix}模型不能超过 {MAX_PROVIDER_MODELS} 个")
    limit = data.get("max_output_tokens")
    if limit in ("", None):
        limit = None
    elif isinstance(limit, bool) or not isinstance(limit, (int, str)):
        raise ValueError(f"{prefix} max_output_tokens 必须是正整数")
    else:
        try:
            limit = int(limit)
        except ValueError:
            raise ValueError(f"{prefix} max_output_tokens 必须是正整数") from None
        if limit <= 0:
            raise ValueError(f"{prefix} max_output_tokens 必须是正整数")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{prefix} enabled 必须是 true 或 false")
    raw_off = data.get("reasoning_off_value")
    if raw_off is None:
        reasoning_off_value: str | None = None
    elif not isinstance(raw_off, str):
        raise ValueError(f"{prefix} reasoning_off_value 必须是字符串")
    else:
        reasoning_off_value = raw_off.strip()
    raw_proxy = text("proxy")
    raw_proxy_mode = text("proxy_mode").lower()
    if not raw_proxy_mode:
        proxy_mode: ProxyMode = "custom" if raw_proxy else "inherit"
    elif raw_proxy_mode in PROXY_MODES:
        proxy_mode = raw_proxy_mode  # type: ignore[assignment]
    else:
        raise ValueError(
            f"{prefix} proxy_mode 只能是 {' / '.join(PROXY_MODES)}，收到：{raw_proxy_mode}"
        )
    if proxy_mode == "custom":
        if not raw_proxy:
            raise ValueError(f"{prefix}已选择自定义代理，请填写代理地址")
        proxy_value: str | None = normalize_proxy_url(raw_proxy, f"{prefix}代理地址")
    else:
        proxy_value = None
    return ProviderConfig(
        id=provider_id,
        name=_normalize_picker_text(
            text("name"), f"{prefix}名称", max_length=MAX_MODEL_LABEL_LENGTH, allow_empty=True
        ),
        api=api,
        base_url=base_url,
        api_key=SecretStr(raw_key.strip()) if raw_key and raw_key.strip() else None,
        api_key_env=key_env or None,
        models=tuple(models),
        max_output_tokens=limit,
        reasoning_off_value=reasoning_off_value,
        proxy_mode=proxy_mode,
        proxy=proxy_value,
        enabled=enabled,
        source=source,
    )


def _parse_aux_models(
    env: Mapping[str, str],
    file_cfg: Mapping[str, object],
    *,
    judge_model: str | None,
    instructions_clean_model: str | None,
) -> AuxModelsConfig:
    """解析 [aux_models] 与环境变量；未填时回退到旧字段 judge_model / instructions_clean_model。"""
    raw = file_cfg.get("aux_models")
    table: Mapping[str, object] = {}
    if raw is not None:
        if not isinstance(raw, dict):
            raise ConfigError("配置文件中的 aux_models 必须是 [aux_models] 表")
        table = raw

    def pick_task(
        key: str,
        env_keys: Sequence[str],
        legacy: str | None = None,
    ) -> str | None:
        for env_key in env_keys:
            val = env.get(env_key)
            if val is not None and val.strip():
                return normalize_model_name(val, f"aux_models.{key}")
        raw_val = table.get(key)
        if raw_val is not None:
            if not isinstance(raw_val, str):
                raise ConfigError(f"aux_models.{key} 必须是字符串")
            cleaned = raw_val.strip()
            return normalize_model_name(cleaned, f"aux_models.{key}") if cleaned else None
        if legacy is not None and legacy.strip():
            return normalize_model_name(legacy, f"aux_models.{key}")
        return None

    try:
        return AuxModelsConfig(
            title=pick_task("title", TITLE_MODEL_ENV),
            suggest=pick_task("suggest", SUGGEST_MODEL_ENV),
            compaction=pick_task("compaction", COMPACTION_MODEL_ENV),
            judge=pick_task("judge", JUDGE_MODEL_ENV, judge_model),
            instructions_clean=pick_task(
                "instructions_clean", INSTRUCTIONS_CLEAN_MODEL_ENV, instructions_clean_model
            ),
            web_digest=pick_task("web_digest", WEB_DIGEST_MODEL_ENV),
            auto_review=pick_task("auto_review", AUTO_REVIEW_MODEL_ENV),
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def resolve_aux_model(settings: Settings, task: str, fallback: str | None = None) -> str:
    """按辅助任务名解析模型；未单独配置时回退到 fallback 或当前主模型。"""
    aux = settings.aux_models
    configured: str | None = None
    if task == "title":
        configured = aux.title
    elif task == "suggest":
        configured = aux.suggest
    elif task == "compaction":
        configured = aux.compaction
    elif task == "judge":
        configured = aux.judge or settings.judge_model
    elif task == "instructions_clean":
        configured = aux.instructions_clean or settings.instructions_clean_model
    elif task == "web_digest":
        configured = aux.web_digest
    elif task == "auto_review":
        configured = aux.auto_review
    if configured:
        return configured
    return fallback or settings.model


def _parse_additional_dirs(
    env: Mapping[str, str],
    file_cfg: Mapping[str, object],
) -> tuple[Path, ...]:
    """解析多目录工作区配置（[workspace].additional_dirs、顶层 additional_dirs 或环境变量）。"""
    env_raw = _pick(env, ADDITIONAL_DIRS_ENV, {}, "additional_dirs")
    items: list[str] = []
    if env_raw:
        items.extend(part.strip() for part in env_raw.split(os.pathsep) if part.strip())
    else:
        workspace_cfg = file_cfg.get("workspace")
        raw: object = None
        if isinstance(workspace_cfg, dict) and "additional_dirs" in workspace_cfg:
            raw = workspace_cfg.get("additional_dirs")
        elif "additional_dirs" in file_cfg:
            raw = file_cfg.get("additional_dirs")
        if raw is not None:
            if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
                raise ConfigError("additional_dirs 必须是字符串数组")
            items.extend(v.strip() for v in raw if v.strip())
    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw_dir in items:
        path = Path(os.path.abspath(os.path.expanduser(raw_dir)))
        if path not in seen:
            seen.add(path)
            resolved.append(path)
    return tuple(resolved)


def _parse_providers(file_cfg: Mapping[str, object]) -> tuple[ProviderConfig, ...]:
    """解析 config.toml 里的 [providers.<id>] 表。"""
    raw = file_cfg.get("providers")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("配置文件中的 providers 必须是 [providers.<id>] 形式的表")
    providers: list[ProviderConfig] = []
    for provider_id, item in raw.items():
        if not isinstance(item, dict):
            raise ConfigError(f"providers.{provider_id} 必须是表")
        try:
            providers.append(build_provider({**item, "id": provider_id}, source="config"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    return tuple(providers)


def providers_path() -> Path:
    """设置界面保存的模型来源（含密钥，仅本人可读）。"""
    return xsgent_home() / "providers.json"


def load_provider_store() -> tuple[dict[str, str], tuple[ProviderConfig, ...]]:
    """读取界面保存的来源；文件不存在、损坏或其中某条不合法时跳过，不影响启动。"""
    try:
        data = json.loads(providers_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}, ()
    if not isinstance(data, dict):
        return {}, ()
    default = data.get("default")
    fields: dict[str, str] = {}
    if isinstance(default, dict):
        for field in ("api_key", "api_key_name"):
            value = default.get(field)
            if isinstance(value, str) and value.strip():
                fields[field] = value.strip()
    items = data.get("providers")
    providers: list[ProviderConfig] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            with contextlib.suppress(ValueError):
                providers.append(build_provider(item, source="ui"))
    return fields, tuple(providers)


def load_saved_providers() -> tuple[ProviderConfig, ...]:
    return load_provider_store()[1]


def save_providers(
    providers: Sequence[ProviderConfig], *, api_key: SecretStr | None = None, api_key_name: str = ""
) -> None:
    """把界面管理的来源写进 providers.json（先写临时文件再替换，权限 0600）。

    这是 providers.json 的唯一写入点；写在 config.toml 里的来源不归这里管，不会被写进去。
    """
    default, _ = load_provider_store()
    if api_key:
        default["api_key"] = api_key.get_secret_value()
    if api_key_name:
        default["api_key_name"] = api_key_name
    payload = {
        "default": default,
        "providers": [
            {
                "id": provider.id,
                "name": provider.name,
                "api": provider.api,
                "base_url": provider.base_url,
                "api_key": provider.api_key.get_secret_value() if provider.api_key else "",
                "api_key_env": provider.api_key_env or "",
                "models": list(provider.models),
                "max_output_tokens": provider.max_output_tokens,
                "reasoning_off_value": provider.reasoning_off_value,
                "proxy_mode": provider.proxy_mode,
                "proxy": provider.proxy or "",
                "enabled": provider.enabled,
            }
            for provider in providers
            if provider.source != "config"
        ],
    }
    path = providers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".providers-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


def merge_providers(
    from_config: Sequence[ProviderConfig], saved: Sequence[ProviderConfig]
) -> tuple[ProviderConfig, ...]:
    """config.toml 里的在前；界面保存的同 id 覆盖它，其余接在后面。"""
    by_id = {provider.id: provider for provider in saved}
    merged = [by_id.pop(provider.id, provider) for provider in from_config]
    return (*merged, *by_id.values())


@dataclass(frozen=True)
class ModelRoute:
    """一个模型名解析出来的去处。"""

    provider: ProviderConfig
    model: str  # 发给接口的模型 id
    name: str  # 规范的全名：默认来源是裸名，其余是 “来源 id/模型 id”


def default_provider(settings: Settings) -> ProviderConfig:
    """顶层 base_url / api_key 对应的隐含来源。"""
    return ProviderConfig(
        id=DEFAULT_PROVIDER_ID,
        name=settings.api_key_name or "默认",
        api=settings.api,
        base_url=settings.base_url,
        api_key=settings.api_key if settings.api_key.get_secret_value() else None,
        source="config",
    )


def all_providers(settings: Settings, *, include_disabled: bool = False) -> list[ProviderConfig]:
    """全部可用的来源：默认来源（配了密钥时）在前，然后是其余启用的来源。"""
    result = [default_provider(settings)] if settings.api_key.get_secret_value() else []
    result += [p for p in settings.providers if include_disabled or p.enabled]
    return result


def _raw_provider_name_prefix(provider: ProviderConfig) -> str:
    cleaned = provider.name.strip().replace("/", "-")
    if not cleaned or cleaned.lower() == DEFAULT_PROVIDER_ID:
        return ""
    return cleaned


def provider_prefix(provider: ProviderConfig, settings: Settings | None = None) -> str:
    """来源的模型前缀：默认来源为空，其余来源优先按名称拼接；重名时回退 id 避免冲突。"""
    if provider.id == DEFAULT_PROVIDER_ID:
        return ""
    candidate = _raw_provider_name_prefix(provider)
    if not candidate:
        return provider.id
    if settings is not None:
        lower = candidate.lower()
        for other in settings.providers:
            if other.id == provider.id:
                continue
            other_cand = _raw_provider_name_prefix(other)
            if other_cand.lower() == lower or other.id.lower() == lower:
                return provider.id
    return candidate


def find_provider(settings: Settings, provider_id: str) -> ProviderConfig | None:
    if provider_id == DEFAULT_PROVIDER_ID:
        return default_provider(settings)
    exact_id = next((p for p in settings.providers if p.id == provider_id), None)
    if exact_id is not None:
        return exact_id
    exact_prefix = next(
        (p for p in settings.providers if provider_prefix(p, settings) == provider_id),
        None,
    )
    if exact_prefix is not None:
        return exact_prefix
    lower = provider_id.lower()
    return next(
        (p for p in settings.providers if provider_prefix(p, settings).lower() == lower),
        None,
    )


def qualify_model(
    provider: str | ProviderConfig,
    model: str,
    settings: Settings | None = None,
) -> str:
    """模型全名：默认来源保留接口原名，其余来源优先按来源名称拼前缀（兼容传 id）。"""
    if isinstance(provider, ProviderConfig):
        prefix = provider_prefix(provider, settings)
        return model if not prefix else f"{prefix}/{model}"
    if provider == DEFAULT_PROVIDER_ID:
        return model
    if settings is not None:
        found = find_provider(settings, provider)
        if found is not None:
            prefix = provider_prefix(found, settings)
            return model if not prefix else f"{prefix}/{model}"
    return f"{provider}/{model}"


def resolve_model(settings: Settings, name: str) -> ModelRoute:
    """模型名 → 来源与模型 id。

    第一个 ``/`` 之前是已知来源名称或 id（含 ``default``）就用那个来源；否则整串交给默认来源，
    所以默认来源里 ``long/gpt-...``、``deepseek/deepseek-chat`` 这类本身带斜杠的模型名照常可用。
    """
    head, separator, rest = name.partition("/")
    if separator and rest:
        provider = find_provider(settings, head)
        if provider is not None:
            return ModelRoute(provider, rest, qualify_model(provider, rest, settings))
    return ModelRoute(default_provider(settings), name, name)


def provider_api_key(provider: ProviderConfig, env: Mapping[str, str] | None = None) -> str:
    """取来源的密钥：指定了环境变量就读它，否则用保存的；都没有时抛 ConfigError。"""
    env = os.environ if env is None else env
    if provider.api_key_env:
        value = env.get(provider.api_key_env, "").strip()
        if value:
            return value
        if provider.api_key is None:
            raise ConfigError(
                f"模型来源 {provider.label} 的密钥环境变量 {provider.api_key_env} 没有设置"
            )
    if provider.api_key is not None and provider.api_key.get_secret_value():
        return provider.api_key.get_secret_value()
    if provider.id == DEFAULT_PROVIDER_ID:
        raise ConfigError(
            "默认来源没有配置 API key：请设置 XSGENT_API_KEY，或在模型名前写上来源 id"
        )
    raise ConfigError(f"模型来源 {provider.label} 没有配置 API key")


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


def _has_setting(
    env: Mapping[str, str],
    env_names: tuple[str, ...],
    file_cfg: Mapping[str, object],
    file_key: str,
) -> bool:
    """检查某个配置项是否在环境变量或配置文件中被显式设置。"""
    if any(env.get(name, "").strip() for name in env_names):
        return True
    return file_key in file_cfg and file_cfg[file_key] is not None


def _pick_nonneg_int(
    env: Mapping[str, str],
    env_names: tuple[str, ...],
    file_cfg: Mapping[str, object],
    file_key: str,
    default: int,
) -> int:
    """按 环境变量 → 配置文件 → 默认值 取一个非负整数配置（允许 0）。"""
    for name in env_names:
        raw = env.get(name, "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError as exc:
                raise ConfigError(f"环境变量 {name} 必须是非负整数：{raw!r}") from exc
            if value < 0:
                raise ConfigError(f"环境变量 {name} 必须是非负整数：{raw!r}")
            return value

    file_value = file_cfg.get(file_key)
    if file_value is not None:
        if isinstance(file_value, bool) or not isinstance(file_value, (int, str)):
            raise ConfigError(f"配置文件中的 {file_key} 必须是非负整数")
        try:
            value = int(file_value)
        except ValueError as exc:
            raise ConfigError(f"配置文件中的 {file_key} 必须是非负整数") from exc
        if value < 0:
            raise ConfigError(f"配置文件中的 {file_key} 必须是非负整数")
        return value
    return default


def _pick_nonneg_float_config(
    env: Mapping[str, str],
    env_names: tuple[str, ...],
    file_cfg: Mapping[str, object],
    file_key: str,
    default: float,
) -> float:
    """按 环境变量 → 配置文件 → 默认值 取非负浮点（秒）。"""
    raw: object = None
    source = f"配置文件中的 {file_key}"
    for name in env_names:
        value = env.get(name, "").strip()
        if value:
            raw, source = value, f"环境变量 {name}"
            break
    else:
        raw = file_cfg.get(file_key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ConfigError(f"{source}必须是非负数（秒）")
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{source}必须是非负数（秒）：{raw!r}") from exc
    if parsed < 0:
        raise ConfigError(f"{source}必须是非负数（秒）：{raw!r}")
    return parsed


def _pick_clean_threshold(env: Mapping[str, str], file_cfg: Mapping[str, object]) -> int | None:
    """项目指令清洗阈值：环境变量 → 配置文件 → 默认值；0 表示关闭（返回 None）。"""
    raw: object = None
    source = "配置文件中的 instructions_clean_threshold"
    for name in INSTRUCTIONS_CLEAN_THRESHOLD_ENV:
        value = env.get(name, "").strip()
        if value:
            raw, source = value, f"环境变量 {name}"
            break
    else:
        raw = file_cfg.get("instructions_clean_threshold")
    if raw is None:
        return DEFAULT_INSTRUCTIONS_CLEAN_THRESHOLD
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ConfigError(f"{source}必须是非负整数（0 表示关闭）")
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{source}必须是非负整数（0 表示关闭）：{raw!r}") from exc
    if value < 0:
        raise ConfigError(f"{source}必须是非负整数（0 表示关闭）：{raw!r}")
    return value or None


_WEB_SEARCH_DEFAULT_BASES = {
    "deepseek": "https://api.deepseek.com",
    "deepseek-official": "https://api.deepseek.com/anthropic/v1",
    "tavily": "https://api.tavily.com",
    "brave": "https://api.search.brave.com",
    "serper": "https://google.serper.dev",
    "searxng": "",
}
_WEB_SEARCH_KEY_ENVS = {
    "deepseek": ("DEEPSEEK_API_KEY",),
    "deepseek-official": ("DEEPSEEK_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "brave": ("BRAVE_SEARCH_API_KEY",),
    "serper": ("SERPER_API_KEY",),
    "searxng": (),
}
_WEB_SEARCH_ALLOWED_KEYS = {
    "provider",
    "api_key",
    "source",
    "base_url",
    "fetch_base_url",
    "model",
    "max_tokens",
    "max_uses",
    "max_results",
    "search_max_queries",
    "timeout_seconds",
    "requests_per_second",
    "send_original_question",
    "fetch",
    "fetch_max_chars",
    "digest",
    "digest_threshold_chars",
    "max_inflight_async",
    "enabled",
}
_DEEPSEEK_OFFICIAL_HOST = "api.deepseek.com"
_DEEPSEEK_WEB_PROVIDERS = frozenset({"deepseek", "deepseek-official"})
_WEB_SEARCH_STORE_KEYS = frozenset(_WEB_SEARCH_ALLOWED_KEYS)


def secret_preview(value: SecretStr | str | None) -> str:
    """密钥的打码预览：前 5 后 4，中间至少藏 8 个字符，否则整串都是点。"""
    if value is None:
        return ""
    raw = value.get_secret_value() if isinstance(value, SecretStr) else value
    if not raw:
        return ""
    if len(raw) < 17:
        return "•" * min(len(raw), 8)
    return f"{raw[:5]}…{raw[-4:]}"


def web_search_store_path() -> Path:
    """设置界面保存的网页搜索配置（含密钥，仅本人可读）。"""
    return xsgent_home() / "web-search.json"


def speech_sources_store_path() -> Path:
    """用户级语音来源配置（含密钥，仅本人可读）。"""
    return xsgent_home() / "speech-sources.json"


MAX_SPEECH_SOURCES = 32
MAX_SPEECH_SOURCE_FIELD_BYTES = 4096
MAX_SPEECH_SOURCES_STORE_BYTES = 256 * 1024


def load_speech_sources_store() -> dict[str, Any]:
    """Only a missing file defaults to disabled. Existing corruption is not empty."""
    path = speech_sources_store_path()
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_SPEECH_SOURCES_STORE_BYTES + 1)
    except FileNotFoundError:
        return {"schema_version": 1, "enabled": False, "default_source_id": "", "sources": []}
    except OSError as exc:
        raise ConfigError("无法读取语音来源配置") from exc
    if len(raw) > MAX_SPEECH_SOURCES_STORE_BYTES:
        raise ConfigError("语音来源配置超出上限")

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate config key")
            result[key] = value
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique_pairs)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigError("语音来源配置损坏，需人工核对") from exc
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or not isinstance(data.get("enabled"), bool)
        or not isinstance(data.get("default_source_id"), str)
        or len(data["default_source_id"]) > 64
        or not isinstance(data.get("sources"), list)
        or len(data["sources"]) > MAX_SPEECH_SOURCES
    ):
        raise ConfigError("语音来源配置版本或结构不支持，需人工核对")
    fields = {
        "id",
        "name",
        "company",
        "protocol",
        "endpoint",
        "model",
        "tier",
        "api_key_name",
        "api_key",
    }
    for row in data["sources"]:
        if (
            not isinstance(row, dict)
            or not all(
                isinstance(row.get(key), str)
                and len(row[key].encode("utf-8", errors="replace")) <= MAX_SPEECH_SOURCE_FIELD_BYTES
                for key in fields
            )
            or not isinstance(row.get("enabled"), bool)
            or not isinstance(row.get("auto_punctuate"), bool)
        ):
            raise ConfigError("语音来源配置字段损坏，需人工核对")
    return data


def save_speech_sources_store(data: Mapping[str, object]) -> None:
    """原子写入 speech-sources.json（临时文件 + 0600 + os.replace）。"""
    path = speech_sources_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".speech-sources-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf8") as stream:
            json.dump(dict(data), stream, ensure_ascii=False, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


# Search source v2: keep old tuning values with the source that uses them.
SEARCH_SOURCE_TUNING_KEYS = _WEB_SEARCH_STORE_KEYS - {
    "provider",
    "source",
    "api_key",
    "base_url",
    "model",
    "enabled",
}
_SEARCH_STORE_V2_MARKER = "_v2_source"


def web_search_default_base(protocol: str) -> str:
    return _WEB_SEARCH_DEFAULT_BASES.get(protocol, "")


def search_origin(url: str) -> tuple[str, str, int]:
    """Strict scheme/host/effective port identity; never include userinfo or URL parameters."""
    try:
        clean = url.strip()
        if any(ch.isspace() or ord(ch) < 32 for ch in clean) or "\\" in clean:
            raise ValueError
        parts = urlsplit(clean)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError
        port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError
        return parts.scheme.lower(), parts.hostname.lower(), port
    except ValueError as exc:
        raise ConfigError(
            "网页搜索地址必须以 http:// 或 https:// 开头的合法 base URL，不得包含凭据、查询或片段"
        ) from exc


def normalize_web_search_base(protocol: str, raw: str = "") -> str:
    """Persist base URLs, accepting historical full request endpoints as input."""
    if protocol not in WEB_SEARCH_PROVIDERS:
        raise ConfigError("不支持的搜索协议")
    base = (raw.strip() or web_search_default_base(protocol)).rstrip("/")
    if not base:
        raise ConfigError("web_search 使用 searxng 需要 base_url")
    search_origin(base)
    suffix = {
        "tavily": "/search",
        "serper": "/search",
        "brave": "/res/v1/web/search",
        "searxng": "/search",
    }.get(protocol)
    if suffix and urlsplit(base).path.endswith(suffix):
        base = base[: -len(suffix)].rstrip("/")
    # The old official-search preset accidentally used the ordinary model endpoint.
    if protocol == "deepseek-official" and (
        search_origin(base) == ("https", _DEEPSEEK_OFFICIAL_HOST, 443)
        and urlsplit(base).path.rstrip("/") == "/v1"
    ):
        return web_search_default_base(protocol)
    return base


MAX_SEARCH_SOURCES = 32
MAX_SEARCH_STORE_BYTES = 512 * 1024


def _read_web_search_disk() -> dict[str, Any] | None:
    try:
        with web_search_store_path().open("rb") as stream:
            raw = stream.read(MAX_SEARCH_STORE_BYTES + 1)
        if len(raw) > MAX_SEARCH_STORE_BYTES:
            raise ConfigError("网页搜索配置超过大小上限")
        data = json.loads(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ConfigError("无法读取网页搜索配置，拒绝覆盖") from exc
    if not isinstance(data, dict):
        raise ConfigError("网页搜索配置必须为对象")
    if "sources" in data:
        if type(data.get("schema_version", 2)) is not int or data.get("schema_version", 2) != 2:
            raise ConfigError("不支持的网页搜索配置版本，拒绝覆盖")
        if (
            not isinstance(data.get("sources"), list)
            or len(data["sources"]) > MAX_SEARCH_SOURCES
            or any(not isinstance(row, dict) for row in data["sources"])
        ):
            raise ConfigError("网页搜索多来源列表格式错误")
    elif "schema_version" in data and (
        type(data["schema_version"]) is not int or data["schema_version"] != 1
    ):
        raise ConfigError("不支持的网页搜索配置版本，拒绝覆盖")
    return data


def has_web_search_sources_store() -> bool:
    data = _read_web_search_disk()
    return data is not None and "sources" in data


def project_web_search_sources_store(data: Mapping[str, object]) -> dict[str, object]:
    """Pure v2 -> runtime projection, with explicit disable when no valid active default."""
    if type(data.get("schema_version", 2)) is not int or data.get("schema_version", 2) != 2:
        raise ConfigError("不支持的网页搜索配置版本")
    enabled = data.get("enabled", False) is True
    default_id = str(data.get("default_source_id") or "").strip()
    sources = data.get("sources")
    chosen: Mapping[str, object] | None = None
    if isinstance(sources, list) and default_id:
        matches = [
            row for row in sources if isinstance(row, Mapping) and row.get("id") == default_id
        ]
        if len(matches) == 1:
            chosen = matches[0]
    flat: dict[str, object] = {
        "enabled": enabled and chosen is not None and chosen.get("enabled", True) is True,
        _SEARCH_STORE_V2_MARKER: True,
    }
    if chosen is None:
        return flat
    for source_key, flat_key in (
        ("protocol", "provider"),
        ("provider_ref", "source"),
        ("api_key", "api_key"),
        ("endpoint", "base_url"),
        ("model", "model"),
    ):
        value = chosen.get(source_key)
        if isinstance(value, str) and value.strip():
            limit = {
                "protocol": 40,
                "provider_ref": 64,
                "api_key": 4096,
                "endpoint": 2048,
                "model": 256,
            }[source_key]
            if len(value) > limit:
                raise ConfigError("网页搜索来源文本字段超过长度上限")
            flat[flat_key] = value
        elif value is not None and not isinstance(value, str):
            raise ConfigError("网页搜索来源字段必须为文本")
    for key in SEARCH_SOURCE_TUNING_KEYS:
        if key in chosen:
            flat[key] = chosen[key]
    # A source with an empty/missing protocol is not another default provider.
    if "provider" not in flat:
        flat["enabled"] = False
    return flat


def _project_v2_web_search_to_flat(data: Mapping[str, object]) -> dict[str, object]:
    return project_web_search_sources_store(data)


def load_web_search_sources_store() -> dict[str, Any]:
    """Read v2 or losslessly map a legacy flat source without writing."""
    data = _read_web_search_disk()
    if data is None:
        return {"schema_version": 2, "enabled": False, "default_source_id": "", "sources": []}
    if "sources" in data:
        return {
            "schema_version": 2,
            "enabled": data.get("enabled", False) is True,
            "default_source_id": str(data.get("default_source_id") or ""),
            "sources": [dict(item) for item in data["sources"]],
        }
    provider = str(data.get("provider") or "").strip().lower()
    if not any(key in data for key in _WEB_SEARCH_STORE_KEYS - {"enabled"}):
        return {
            "schema_version": 2,
            "enabled": bool(data.get("enabled", False)),
            "default_source_id": "",
            "sources": [],
        }
    protocol = provider or DEFAULT_WEB_SEARCH_PROVIDER
    legacy_id = f"legacy-{protocol}"
    row = {
        "id": legacy_id,
        "name": f"原有 {protocol} 搜索",
        "company": protocol,
        "protocol": protocol,
        "endpoint": str(data.get("base_url") or ""),
        "model": str(data.get("model") or ""),
        "provider_ref": str(data.get("source") or ""),
        "enabled": True,
        "api_key_name": "",
        "api_key": str(data.get("api_key") or ""),
        **{key: data[key] for key in SEARCH_SOURCE_TUNING_KEYS if key in data},
    }
    return {
        "schema_version": 2,
        "enabled": bool(data.get("enabled", True)),
        "default_source_id": legacy_id,
        "sources": [row],
    }


def _write_web_search_data(payload: Mapping[str, object]) -> None:
    path = web_search_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".web-search-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf8") as stream:
            encoded = json.dumps(dict(payload), ensure_ascii=False, indent=2)
            if len(encoded.encode("utf8")) > MAX_SEARCH_STORE_BYTES:
                raise ConfigError("网页搜索配置超过大小上限")
            stream.write(encoded)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


def save_web_search_sources_store(data: Mapping[str, object]) -> None:
    """Write validated v2 sources without overwriting unknown/corrupt schemas."""
    _read_web_search_disk()
    if type(data.get("schema_version")) is not int or data.get("schema_version") != 2:
        raise ConfigError("不支持的网页搜索配置版本，拒绝覆盖")
    rows = data.get("sources")
    if (
        not isinstance(rows, list)
        or len(rows) > MAX_SEARCH_SOURCES
        or any(
            not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"]
            for row in rows
        )
        or type(data.get("enabled")) is not bool
        or not isinstance(data.get("default_source_id"), str)
    ):
        raise ConfigError("网页搜索多来源列表格式错误")
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ConfigError("网页搜索来源 ID 重复")
    projected = project_web_search_sources_store(data)
    if data["enabled"] and not projected.get("enabled"):
        raise ConfigError("启用网页搜索前必须选择有效的已启用默认搜索来源")
    _write_web_search_data(data)


def load_web_search_store() -> dict[str, object]:
    """Read the current flat runtime view (v2 carries a private parsing marker)."""
    data = _read_web_search_disk()
    if data is None:
        return {}
    if "sources" in data:
        return project_web_search_sources_store(data)
    return {k: v for k, v in data.items() if k in _WEB_SEARCH_STORE_KEYS}


def save_web_search_store(data: Mapping[str, object]) -> None:
    """Legacy writer may update legacy data, but never erase a v2 list."""
    existing = _read_web_search_disk()
    payload: dict[str, object] = {}
    for key in sorted(_WEB_SEARCH_STORE_KEYS):
        value = data.get(key)
        if value is None:
            continue
        if key == "api_key":
            secret = (
                value.get_secret_value().strip()
                if isinstance(value, SecretStr)
                else (value.strip() if isinstance(value, str) else "")
            )
            if secret:
                payload[key] = secret
        else:
            payload[key] = value
    if existing is not None and "sources" in existing:
        old = {
            key: value
            for key, value in project_web_search_sources_store(existing).items()
            if key in _WEB_SEARCH_STORE_KEYS
        }
        if payload != old:
            raise ConfigError("网页搜索已迁移到多来源，请使用来源设置保存")
        return
    _write_web_search_data(payload)


def read_web_search_toml(path: Path | None = None) -> dict[str, object] | None:
    """读取 config.toml 的 [web_search] 表；不存在或文件损坏时返回 None。"""
    target = config_path() if path is None else path
    try:
        file_cfg = _load_config_file(target)
    except ConfigError:
        return None
    raw = file_cfg.get("web_search")
    return raw if isinstance(raw, dict) else None


def has_web_search_config_toml(path: Path | None = None) -> bool:
    """检查 config.toml 是否定义了 [web_search] 表（存在时只读优先于 web-search.json）。"""
    target = config_path() if path is None else path
    try:
        file_cfg = _load_config_file(target)
    except ConfigError:
        return False
    return file_cfg.get("web_search") is not None


def resolve_web_search_config(
    *,
    env: Mapping[str, str] | None = None,
    path: Path | None = None,
    store_cfg: Mapping[str, object] | None = None,
    providers: Sequence[ProviderConfig] = (),
    default_api_key: str | None = None,
    default_base_url: str = DEFAULT_BASE_URL,
    default_api: str = DEFAULT_API_KIND,
) -> WebSearchConfig | None:
    """按 环境变量 > config.toml [web_search] > web-search.json > 默认值 解析网页搜索配置。"""
    eff_env = os.environ if env is None else env
    toml_raw = read_web_search_toml(path)
    file_cfg: dict[str, object] = {"web_search": toml_raw} if toml_raw is not None else {}
    eff_store = load_web_search_store() if store_cfg is None else store_cfg
    return _parse_web_search(
        eff_env,
        file_cfg,
        store_cfg=eff_store,
        providers=providers,
        default_api_key=default_api_key,
        default_base_url=default_base_url,
        default_api=default_api,
    )


def resolve_search_source_config(
    row: Mapping[str, object],
    providers: Sequence[ProviderConfig],
    env: Mapping[str, str],
) -> WebSearchConfig:
    """Resolve an explicit draft as it would run, ignoring unrelated global source overrides."""
    projected = project_web_search_sources_store(
        {
            "schema_version": 2,
            "enabled": True,
            "default_source_id": "draft",
            "sources": [{**row, "id": "draft", "enabled": True}],
        }
    )
    protocol = str(projected.get("provider") or "")
    reference = str(projected.get("source") or "")
    if reference:
        if projected.get("api_key"):
            raise ConfigError("搜索来源不能同时填写 API Key 和引用模型来源")
        base_url, secret = resolve_search_provider_reference(
            protocol,
            reference,
            str(projected.get("base_url") or ""),
            providers,
            env,
            fetch_base_url=str(projected.get("fetch_base_url") or ""),
        )
        projected["base_url"] = base_url
        projected["api_key"] = secret or ""
        projected.pop("source", None)
    resolved = _parse_web_search({}, {}, store_cfg=projected)
    if resolved is None:
        raise ConfigError("未选定有效的搜索来源")
    return resolved.model_copy(update={"source": reference or None})


def _web_search_value(
    env: Mapping[str, str],
    raw: Mapping[str, object],
    env_names: tuple[str, ...],
    key: str,
) -> str | None:
    """按环境变量 → 配置文件取一个字符串；未设置返回 None。"""
    for name in env_names:
        value = env.get(name, "").strip()
        if value:
            return value
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"配置文件中的 web_search.{key} 必须是字符串")
    return value.strip() or None


def _web_search_int(
    env: Mapping[str, str],
    raw: Mapping[str, object],
    env_names: tuple[str, ...],
    key: str,
    *,
    min_value: int = 1,
    max_value: int = 10,
) -> int | None:
    raw_value: str | int | float | None = None
    for name in env_names:
        if value := env.get(name, "").strip():
            raw_value = value
            break
    else:
        candidate = raw.get(key)
        if isinstance(candidate, (str, int, float)) and not isinstance(candidate, bool):
            raw_value = candidate
        elif candidate is not None:
            raise ConfigError(f"web_search.{key} 必须是正整数：{candidate!r}")
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        raise ConfigError(f"web_search.{key} 必须是正整数：{raw_value!r}")
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"web_search.{key} 必须是正整数：{raw_value!r}") from exc
    if not min_value <= parsed <= max_value:
        raise ConfigError(f"web_search.{key} 必须在 {min_value} 到 {max_value} 之间：{parsed}")
    return parsed


def _web_search_bool(
    env: Mapping[str, str],
    raw: Mapping[str, object],
    env_names: tuple[str, ...],
    key: str,
) -> bool | None:
    raw_value: object = None
    for name in env_names:
        if value := env.get(name, "").strip():
            raw_value = value
            break
    else:
        raw_value = raw.get(key)
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, str):
        lowered = raw_value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    raise ConfigError(f"web_search.{key} 必须是布尔值（true/false/1/0/yes/no）：{raw_value!r}")


def _web_search_float(
    env: Mapping[str, str], raw: Mapping[str, object], env_names: tuple[str, ...], key: str
) -> float | None:
    raw_value: str | int | float | None = None
    for name in env_names:
        if value := env.get(name, "").strip():
            raw_value = value
            break
    else:
        candidate = raw.get(key)
        if isinstance(candidate, (str, int, float)) and not isinstance(candidate, bool):
            raw_value = candidate
        elif candidate is not None:
            raise ConfigError(f"web_search.{key} 必须是正数：{candidate!r}")
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        raise ConfigError(f"web_search.{key} 必须是正数：{raw_value!r}")
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"web_search.{key} 必须是正数：{raw_value!r}") from exc
    if not 0 < parsed <= 120:
        raise ConfigError(f"web_search.{key} 必须在 0 到 120 秒之间：{raw_value!r}")
    return parsed


def _infer_web_search_provider(env: Mapping[str, str]) -> str:
    """未显式配置提供方时，按已设置的提供方默认 API key 环境变量推断，否则用默认（DeepSeek）。"""
    if env.get("XSGENT_WEB_SEARCH_API_KEY", "").strip():
        return DEFAULT_WEB_SEARCH_PROVIDER
    for provider, names in _WEB_SEARCH_KEY_ENVS.items():
        if any(env.get(name, "").strip() for name in names):
            return provider
    return DEFAULT_WEB_SEARCH_PROVIDER


def _is_deepseek_official_host(url: str) -> bool:
    """Only the canonical HTTPS origin may inherit automatic DeepSeek credentials."""
    try:
        return search_origin(url) == ("https", _DEEPSEEK_OFFICIAL_HOST, 443)
    except ConfigError:
        return False


def _origin_url(url: str) -> str:
    """提取 URL 的 scheme://netloc origin 部分。"""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _provider_secret_value(provider: ProviderConfig, env: Mapping[str, str]) -> str | None:
    """按 api_key_env → api_key 顺序取模型来源密钥。"""
    if provider.api_key_env:
        val = env.get(provider.api_key_env, "").strip()
        if val:
            return val
    if provider.api_key is not None:
        val = provider.api_key.get_secret_value().strip()
        if val:
            return val
    return None


_WEB_SEARCH_REFERENCE_APIS = frozenset({"openai", "openai-chat", "openai-responses", "anthropic"})


def resolve_search_provider_reference(
    protocol: str,
    reference: str,
    endpoint: str,
    providers: Sequence[ProviderConfig],
    env: Mapping[str, str],
    *,
    fetch_base_url: str = "",
    require_key: bool = True,
) -> tuple[str, str | None]:
    """Resolve exactly one enabled same-origin HTTPS model source; shared by tests/runtime."""
    if protocol not in _DEEPSEEK_WEB_PROVIDERS:
        raise ConfigError("该搜索协议不支持引用模型来源")
    matched = next((row for row in providers if row.id == reference), None)
    if matched is None:
        raise ConfigError("web_search.source 指定的模型来源不存在")
    if not matched.enabled or matched.api not in _WEB_SEARCH_REFERENCE_APIS:
        raise ConfigError("引用的模型来源已停用或协议不支持")
    model_origin = search_origin(matched.base_url)
    if model_origin[0] != "https":
        raise ConfigError("引用模型来源的密钥必须使用 HTTPS")
    base = normalize_web_search_base(protocol, endpoint or _origin_url(matched.base_url))
    if search_origin(base) != model_origin:
        raise ConfigError("搜索端点必须与引用的模型来源同源（scheme/host/port）")
    if fetch_base_url and search_origin(fetch_base_url) != model_origin:
        raise ConfigError("抓取端点必须与引用的模型来源同源（scheme/host/port）")
    key = _provider_secret_value(matched, env)
    if require_key and not key:
        raise ConfigError("引用的模型来源缺少 API Key")
    return base, key


def _find_deepseek_fallback_key(
    default_api_key: str | None,
    default_base_url: str,
    providers: Sequence[ProviderConfig],
    env: Mapping[str, str],
) -> str | None:
    """查找主机名严格为 api.deepseek.com 的模型来源密钥（默认来源优先，其次 providers 顺序）。"""
    if default_api_key and default_api_key.strip() and _is_deepseek_official_host(default_base_url):
        return default_api_key.strip()
    for item in providers:
        if not item.enabled:
            continue
        if not _is_deepseek_official_host(item.base_url):
            continue
        if key := _provider_secret_value(item, env):
            return key
    return None


def _resolve_web_search_source(
    source: str,
    default_api_key: str | None,
    default_base_url: str,
    providers: Sequence[ProviderConfig],
    env: Mapping[str, str],
) -> tuple[str | None, str]:
    """解析 [web_search] source 指定的模型来源，返回 (api_key, base_url)；不存在抛 ConfigError。"""
    if source == "default":
        cleaned_key = (
            default_api_key.strip() if default_api_key and default_api_key.strip() else None
        )
        return cleaned_key, default_base_url
    for item in providers:
        if item.id == source:
            return _provider_secret_value(item, env), item.base_url
    raise ConfigError(f"web_search.source 指定的模型来源不存在：{source!r}")


def _parse_auto_review(
    env: Mapping[str, str],
    file_cfg: Mapping[str, object],
) -> AutoReviewConfig:
    """解析 [auto_review] 表与环境变量；默认关闭，非法值抛 ConfigError。"""
    raw = file_cfg.get("auto_review")
    table: Mapping[str, object] = {}
    if raw is not None:
        if not isinstance(raw, dict):
            raise ConfigError("配置文件中的 auto_review 必须是 [auto_review] 表")
        table = raw
    allowed = frozenset({"enabled", "timeout_seconds"})
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"auto_review 有未知配置项：{'、'.join(unknown)}")

    enabled_raw: object = None
    for key in AUTO_REVIEW_ENABLED_ENV:
        if value := env.get(key, "").strip():
            enabled_raw = value
            break
    else:
        enabled_raw = table.get("enabled")
    if enabled_raw is None:
        enabled = False
    elif isinstance(enabled_raw, bool):
        enabled = enabled_raw
    elif isinstance(enabled_raw, str):
        lowered = enabled_raw.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            enabled = True
        elif lowered in ("false", "0", "no", "off"):
            enabled = False
        else:
            raise ConfigError(f"auto_review.enabled 必须是布尔值：{enabled_raw!r}")
    else:
        raise ConfigError(f"auto_review.enabled 必须是布尔值：{enabled_raw!r}")

    timeout_raw: object = None
    for key in AUTO_REVIEW_TIMEOUT_ENV:
        if value := env.get(key, "").strip():
            timeout_raw = value
            break
    else:
        timeout_raw = table.get("timeout_seconds", AUTO_REVIEW_DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float, str)):
        raise ConfigError(f"auto_review.timeout_seconds 必须是 1–60 秒的数值：{timeout_raw!r}")
    try:
        timeout = float(timeout_raw)
    except ValueError as exc:
        raise ConfigError(
            f"auto_review.timeout_seconds 必须是 1–60 秒的数值：{timeout_raw!r}"
        ) from exc
    if not math.isfinite(timeout) or not (
        AUTO_REVIEW_TIMEOUT_MIN_SECONDS <= timeout <= AUTO_REVIEW_TIMEOUT_MAX_SECONDS
    ):
        raise ConfigError(f"auto_review.timeout_seconds 必须在 1–60 秒之间：{timeout_raw!r}")
    return AutoReviewConfig(enabled=enabled, timeout_seconds=timeout)


def _parse_web_search(
    env: Mapping[str, str],
    file_cfg: Mapping[str, object],
    *,
    store_cfg: Mapping[str, object] | None = None,
    providers: Sequence[ProviderConfig] = (),
    default_api_key: str | None = None,
    default_base_url: str = DEFAULT_BASE_URL,
    default_api: str = DEFAULT_API_KIND,
) -> WebSearchConfig | None:
    """解析 [web_search] / web-search.json 与 XSGENT_WEB_SEARCH_* 环境变量。

    读取优先级：环境变量 > config.toml 的 [web_search] > web-search.json > 默认值。
    config.toml 存在 [web_search] 时整体接管（不混入 web-search.json，防跨 provider 串 key）。
    """
    raw = file_cfg.get("web_search")
    if raw is not None and not isinstance(raw, dict):
        raise ConfigError("配置文件中的 web_search 必须是表（用 [web_search] 配置）")
    if raw is not None:
        table: Mapping[str, object] = raw
        has_file_or_store = True
    elif store_cfg:
        table = store_cfg
        has_file_or_store = True
    else:
        table = {}
        has_file_or_store = False
    provider_key_envs = tuple(name for names in _WEB_SEARCH_KEY_ENVS.values() for name in names)
    v2 = raw is None and table.get(_SEARCH_STORE_V2_MARKER) is True
    external_route = False
    if v2:
        table = {key: value for key, value in table.items() if key != _SEARCH_STORE_V2_MARKER}
        route_envs = (
            *WEB_SEARCH_PROVIDER_ENV,
            *WEB_SEARCH_SOURCE_ENV,
            *WEB_SEARCH_API_KEY_ENV,
            *WEB_SEARCH_BASE_URL_ENV,
            *WEB_SEARCH_FETCH_BASE_URL_ENV,
            *DEEPSEEK_SEARCH_BASE_URL_ENV,
        )
        # An external route/auth override is its own source; never mix it with a saved key/ref.
        if any(env.get(key, "").strip() for key in route_envs):
            table = {}
            external_route = True
        elif table.get("enabled") is False:
            return None
    env_configured = any(
        env.get(name, "").strip()
        for names in (
            WEB_SEARCH_PROVIDER_ENV,
            WEB_SEARCH_API_KEY_ENV,
            WEB_SEARCH_SOURCE_ENV,
            WEB_SEARCH_BASE_URL_ENV,
            WEB_SEARCH_FETCH_BASE_URL_ENV,
            WEB_SEARCH_MODEL_ENV,
            WEB_SEARCH_MAX_TOKENS_ENV,
            WEB_SEARCH_MAX_USES_ENV,
            WEB_SEARCH_MAX_RESULTS_ENV,
            WEB_SEARCH_MAX_QUERIES_ENV,
            WEB_SEARCH_RPS_ENV,
            WEB_SEARCH_SEND_ORIGINAL_QUESTION_ENV,
            WEB_SEARCH_FETCH_ENV,
            WEB_SEARCH_FETCH_MAX_CHARS_ENV,
            WEB_SEARCH_DIGEST_ENV,
            WEB_SEARCH_DIGEST_THRESHOLD_ENV,
            WEB_SEARCH_MAX_INFLIGHT_ASYNC_ENV,
            WEB_SEARCH_ENABLED_ENV,
            WEB_SEARCH_TIMEOUT_ENV,
            provider_key_envs,
        )
        for name in names
    )
    if not has_file_or_store and not env_configured:
        fallback_key = _find_deepseek_fallback_key(
            default_api_key, default_base_url, providers, env
        )
        if not fallback_key:
            return None
        return WebSearchConfig(
            provider=DEFAULT_WEB_SEARCH_PROVIDER,
            api_key=SecretStr(fallback_key),
            base_url=_WEB_SEARCH_DEFAULT_BASES[DEFAULT_WEB_SEARCH_PROVIDER],
            max_results=DEFAULT_WEB_SEARCH_MAX_RESULTS,
            timeout_seconds=DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS,
        )
    unknown = sorted(set(table) - _WEB_SEARCH_ALLOWED_KEYS)
    if unknown:
        raise ConfigError(f"web_search 有未知配置项：{'、'.join(unknown)}")
    enabled = _web_search_bool(env, table, WEB_SEARCH_ENABLED_ENV, "enabled")
    if enabled is False:
        return None
    configured_provider = _web_search_value(env, table, WEB_SEARCH_PROVIDER_ENV, "provider")
    provider = (configured_provider or _infer_web_search_provider(env)).lower()
    if provider not in WEB_SEARCH_PROVIDERS:
        choices = "、".join(WEB_SEARCH_PROVIDERS)
        raise ConfigError(f"web_search.provider 只能是 {choices}：{provider!r}")

    source = _web_search_value(env, table, WEB_SEARCH_SOURCE_ENV, "source")
    explicit_base_url = _web_search_value(env, table, WEB_SEARCH_BASE_URL_ENV, "base_url")
    if not explicit_base_url and provider == "deepseek-official":
        explicit_base_url = env.get(DEEPSEEK_SEARCH_BASE_URL_ENV[0], "").strip()
    fetch_base_url = (
        _web_search_value(env, table, WEB_SEARCH_FETCH_BASE_URL_ENV, "fetch_base_url") or ""
    )
    if fetch_base_url:
        search_origin(fetch_base_url)

    key_envs = (*WEB_SEARCH_API_KEY_ENV, *_WEB_SEARCH_KEY_ENVS[provider])
    api_key = _web_search_value(
        env, table, () if v2 and not external_route else key_envs, "api_key"
    )
    if source is not None:
        refs = [
            ProviderConfig(
                id=DEFAULT_PROVIDER_ID,
                api=default_api,
                base_url=default_base_url,
                api_key=SecretStr(default_api_key) if default_api_key else None,
            ),
            *providers,
        ]
        if v2 and api_key:
            raise ConfigError("搜索来源不能同时填写 API Key 和引用模型来源")
        base_url, source_key = resolve_search_provider_reference(
            provider,
            source,
            explicit_base_url or "",
            refs,
            env,
            fetch_base_url=fetch_base_url,
            require_key=not bool(api_key),
        )
        api_key = api_key or source_key
    else:
        base_url = normalize_web_search_base(provider, explicit_base_url or "")
        if (
            not v2
            and not api_key
            and provider in _DEEPSEEK_WEB_PROVIDERS
            and _is_deepseek_official_host(base_url)
            and (not fetch_base_url or _is_deepseek_official_host(fetch_base_url))
        ):
            api_key = _find_deepseek_fallback_key(default_api_key, default_base_url, providers, env)
    if not fetch_base_url and provider == "deepseek-official":
        fetch_base_url = f"{_origin_url(base_url)}/v1/tools"
    if (
        v2
        and api_key
        and (
            search_origin(base_url)[0] != "https"
            or (fetch_base_url and search_origin(fetch_base_url)[0] != "https")
        )
    ):
        raise ConfigError("含凭据的多来源搜索及抓取端点必须使用 HTTPS")
    if provider != "searxng" and not api_key:
        raise ConfigError(
            f"web_search 使用 {provider} 需要 api_key（配置文件 [web_search] 或 "
            f"环境变量 {' / '.join(key_envs)}）"
        )
    model_raw = _web_search_value(env, table, WEB_SEARCH_MODEL_ENV, "model")
    if model_raw is not None:
        try:
            ws_model: str | None = normalize_model_name(model_raw, "web_search.model")
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    else:
        ws_model = None
    max_tokens = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_MAX_TOKENS_ENV,
            "max_tokens",
            min_value=1,
            max_value=32768,
        )
        or DEFAULT_WEB_SEARCH_MAX_TOKENS
    )
    max_uses = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_MAX_USES_ENV,
            "max_uses",
            min_value=1,
            max_value=20,
        )
        or DEFAULT_WEB_SEARCH_MAX_USES
    )
    max_results = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_MAX_RESULTS_ENV,
            "max_results",
            min_value=1,
            max_value=50,
        )
        or DEFAULT_WEB_SEARCH_MAX_RESULTS
    )
    search_max_queries = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_MAX_QUERIES_ENV,
            "search_max_queries",
            min_value=1,
            max_value=10,
        )
        or DEFAULT_WEB_SEARCH_MAX_QUERIES
    )
    requests_per_second = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_RPS_ENV,
            "requests_per_second",
            min_value=1,
            max_value=50,
        )
        or DEFAULT_WEB_SEARCH_RPS
    )
    fetch_max_chars = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_FETCH_MAX_CHARS_ENV,
            "fetch_max_chars",
            min_value=1000,
            max_value=1_000_000,
        )
        or DEFAULT_WEB_SEARCH_FETCH_MAX_CHARS
    )
    digest_threshold_chars = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_DIGEST_THRESHOLD_ENV,
            "digest_threshold_chars",
            min_value=500,
            max_value=50_000,
        )
        or DEFAULT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS
    )
    max_inflight_async = (
        _web_search_int(
            env,
            table,
            WEB_SEARCH_MAX_INFLIGHT_ASYNC_ENV,
            "max_inflight_async",
            min_value=1,
            max_value=10,
        )
        or DEFAULT_WEB_SEARCH_MAX_INFLIGHT_ASYNC
    )
    send_original_question = _web_search_bool(
        env, table, WEB_SEARCH_SEND_ORIGINAL_QUESTION_ENV, "send_original_question"
    )
    fetch = _web_search_bool(env, table, WEB_SEARCH_FETCH_ENV, "fetch")
    digest = _web_search_bool(env, table, WEB_SEARCH_DIGEST_ENV, "digest")
    timeout_seconds = (
        _web_search_float(env, table, WEB_SEARCH_TIMEOUT_ENV, "timeout_seconds")
        or DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS
    )
    return WebSearchConfig(
        provider=provider,
        api_key=SecretStr(api_key) if api_key else None,
        source=source,
        base_url=base_url.rstrip("/"),
        fetch_base_url=fetch_base_url.rstrip("/"),
        model=ws_model,
        max_tokens=max_tokens,
        max_uses=max_uses,
        max_results=max_results,
        search_max_queries=search_max_queries,
        timeout_seconds=timeout_seconds,
        requests_per_second=requests_per_second,
        send_original_question=bool(send_original_question),
        fetch=True if fetch is None else fetch,
        fetch_max_chars=fetch_max_chars,
        digest=True if digest is None else digest,
        digest_threshold_chars=digest_threshold_chars,
        max_inflight_async=max_inflight_async,
        enabled=enabled,
    )


@dataclass(frozen=True)
class _BranchSettingsFragment:
    """分支引擎配置解析片段（0035 PR3 纯函数拆解）。"""

    max_active_branches: int
    max_branch_depth: int
    max_idle_branches: int
    branch_max_turns: int
    branch_timeout_seconds: int
    branch_model: str | None
    branch_reasoning_effort: str | None
    branch_router_model: str | None
    branch_router_effort: str | None
    branch_default_context: str
    branch_inherit_mcp: bool
    branch_router_enabled: bool
    branch_max_active_routers: int
    branch_router_debounce_ms: int
    branch_prune_policy: str
    branch_verifier_timeout_seconds: int
    branch_verifier_max_turns: int
    branch_verifier_token_limit: int | None
    branch_require_review_items: bool
    branch_require_verifier_checks: bool


def _parse_branch_settings(
    *,
    env: Mapping[str, str],
    file_cfg: Mapping[str, object],
    max_active_subagents: int,
    max_subagent_depth: int,
    subagent_max_turns: int,
    subagent_timeout_seconds: int,
    subagent_model: str | None,
    subagent_reasoning_effort: str | None,
    subagent_inherit_mcp: bool,
) -> _BranchSettingsFragment:
    """解析统一分支引擎配置（新键优先，未设置时平滑回退到旧 subagent_* 键）。"""
    legacy_active_set = _has_setting(
        env, MAX_ACTIVE_SUBAGENTS_ENV, file_cfg, "max_active_subagents"
    )
    max_active_branches = _pick_int(
        env,
        MAX_ACTIVE_BRANCHES_ENV,
        file_cfg,
        "max_active_branches",
        max_active_subagents if legacy_active_set else DEFAULT_MAX_ACTIVE_BRANCHES,
    )
    legacy_depth_set = _has_setting(env, MAX_SUBAGENT_DEPTH_ENV, file_cfg, "max_subagent_depth")
    max_branch_depth = _pick_int(
        env,
        MAX_BRANCH_DEPTH_ENV,
        file_cfg,
        "max_branch_depth",
        max_subagent_depth if legacy_depth_set else DEFAULT_MAX_BRANCH_DEPTH,
    )
    max_idle_branches = _pick_int(
        env,
        MAX_IDLE_BRANCHES_ENV,
        file_cfg,
        "max_idle_branches",
        DEFAULT_MAX_IDLE_BRANCHES,
    )
    branch_max_turns = _pick_int(
        env,
        BRANCH_MAX_TURNS_ENV,
        file_cfg,
        "branch_max_turns",
        subagent_max_turns,
    )
    branch_timeout_seconds = _pick_int(
        env,
        BRANCH_TIMEOUT_ENV,
        file_cfg,
        "branch_timeout_seconds",
        subagent_timeout_seconds,
    )
    branch_model_raw = _pick(env, BRANCH_MODEL_ENV, file_cfg, "branch_model")
    branch_router_model_raw = _pick(env, BRANCH_ROUTER_MODEL_ENV, file_cfg, "branch_router_model")
    branch_effort_set = _has_setting(
        env, BRANCH_REASONING_EFFORT_ENV, file_cfg, "branch_reasoning_effort"
    )
    branch_router_effort_set = _has_setting(
        env, BRANCH_ROUTER_EFFORT_ENV, file_cfg, "branch_router_effort"
    )
    try:
        branch_model = (
            normalize_model_name(branch_model_raw, "branch_model")
            if branch_model_raw
            else subagent_model
        )
        branch_reasoning_effort = (
            normalize_reasoning_effort(
                _pick(env, BRANCH_REASONING_EFFORT_ENV, file_cfg, "branch_reasoning_effort")
            )
            if branch_effort_set
            else subagent_reasoning_effort
        )
        branch_router_model = (
            normalize_model_name(branch_router_model_raw, "branch_router_model")
            if branch_router_model_raw
            else None
        )
        branch_router_effort = (
            normalize_reasoning_effort(
                _pick(env, BRANCH_ROUTER_EFFORT_ENV, file_cfg, "branch_router_effort")
            )
            if branch_router_effort_set
            else DEFAULT_BRANCH_ROUTER_EFFORT
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    branch_default_context = (
        _pick(
            env,
            BRANCH_DEFAULT_CONTEXT_ENV,
            file_cfg,
            "branch_default_context",
            DEFAULT_BRANCH_DEFAULT_CONTEXT,
        )
        or DEFAULT_BRANCH_DEFAULT_CONTEXT
    ).lower()
    if branch_default_context not in BRANCH_CONTEXT_MODES:
        raise ConfigError(
            f"branch_default_context 只能是 {' / '.join(BRANCH_CONTEXT_MODES)}，"
            f"收到：{branch_default_context!r}"
        )
    if _has_setting(env, BRANCH_INHERIT_MCP_ENV, file_cfg, "branch_inherit_mcp"):
        branch_inherit_raw = env.get(
            BRANCH_INHERIT_MCP_ENV[0],
            file_cfg.get("branch_inherit_mcp", DEFAULT_SUBAGENT_INHERIT_MCP),
        )
        branch_inherit_mcp = str(branch_inherit_raw).strip().lower() in ("1", "true", "yes", "on")
    else:
        branch_inherit_mcp = subagent_inherit_mcp
    router_enabled_raw = env.get(
        BRANCH_ROUTER_ENABLED_ENV[0],
        file_cfg.get("branch_router_enabled", DEFAULT_BRANCH_ROUTER_ENABLED),
    )
    branch_router_enabled = str(router_enabled_raw).strip().lower() in ("1", "true", "yes", "on")
    branch_max_active_routers = _pick_int(
        env,
        BRANCH_MAX_ACTIVE_ROUTERS_ENV,
        file_cfg,
        "branch_max_active_routers",
        DEFAULT_BRANCH_MAX_ACTIVE_ROUTERS,
    )
    branch_router_debounce_ms = _pick_nonneg_int(
        env,
        BRANCH_ROUTER_DEBOUNCE_MS_ENV,
        file_cfg,
        "branch_router_debounce_ms",
        DEFAULT_BRANCH_ROUTER_DEBOUNCE_MS,
    )
    branch_prune_policy = (
        _pick(
            env,
            BRANCH_PRUNE_POLICY_ENV,
            file_cfg,
            "branch_prune_policy",
            DEFAULT_BRANCH_PRUNE_POLICY,
        )
        or DEFAULT_BRANCH_PRUNE_POLICY
    ).lower()
    if branch_prune_policy not in BRANCH_PRUNE_POLICIES:
        raise ConfigError(
            f"branch_prune_policy 只能是 {' / '.join(BRANCH_PRUNE_POLICIES)}，"
            f"收到：{branch_prune_policy!r}"
        )
    branch_verifier_timeout_seconds = _pick_int(
        env,
        BRANCH_VERIFIER_TIMEOUT_SECONDS_ENV,
        file_cfg,
        "branch_verifier_timeout_seconds",
        DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS,
    )
    if not 1 <= branch_verifier_timeout_seconds <= 3600:
        raise ConfigError(
            f"branch_verifier_timeout_seconds 必须在 1..3600 之间，"
            f"收到：{branch_verifier_timeout_seconds}"
        )
    branch_verifier_max_turns = _pick_int(
        env,
        BRANCH_VERIFIER_MAX_TURNS_ENV,
        file_cfg,
        "branch_verifier_max_turns",
        DEFAULT_BRANCH_VERIFIER_MAX_TURNS,
    )
    if not 1 <= branch_verifier_max_turns <= 100:
        raise ConfigError(
            f"branch_verifier_max_turns 必须在 1..100 之间，收到：{branch_verifier_max_turns}"
        )
    token_limit_raw = env.get(
        BRANCH_VERIFIER_TOKEN_LIMIT_ENV[0],
        file_cfg.get("branch_verifier_token_limit", DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT),
    )
    if token_limit_raw is None or str(token_limit_raw).strip() in ("", "0"):
        branch_verifier_token_limit: int | None = None
    else:
        branch_verifier_token_limit = _pick_int(
            env,
            BRANCH_VERIFIER_TOKEN_LIMIT_ENV,
            file_cfg,
            "branch_verifier_token_limit",
            DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT,
        )
        if branch_verifier_token_limit < 10_000:
            raise ConfigError(
                "branch_verifier_token_limit 必须为 None、0 或 >= 10000，"
                f"收到：{branch_verifier_token_limit}"
            )
    require_items_raw = env.get(
        BRANCH_REQUIRE_REVIEW_ITEMS_ENV[0],
        file_cfg.get("branch_require_review_items", DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS),
    )
    branch_require_review_items = str(require_items_raw).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    require_verifier_checks_raw = env.get(
        BRANCH_REQUIRE_VERIFIER_CHECKS_ENV[0],
        file_cfg.get("branch_require_verifier_checks", DEFAULT_BRANCH_REQUIRE_VERIFIER_CHECKS),
    )
    branch_require_verifier_checks = (
        require_verifier_checks_raw
        if isinstance(require_verifier_checks_raw, bool)
        else str(require_verifier_checks_raw).strip().lower() in ("1", "true", "yes", "on")
    )
    return _BranchSettingsFragment(
        max_active_branches=max_active_branches,
        max_branch_depth=max_branch_depth,
        max_idle_branches=max_idle_branches,
        branch_max_turns=branch_max_turns,
        branch_timeout_seconds=branch_timeout_seconds,
        branch_model=branch_model,
        branch_reasoning_effort=branch_reasoning_effort,
        branch_router_model=branch_router_model,
        branch_router_effort=branch_router_effort,
        branch_default_context=branch_default_context,
        branch_inherit_mcp=branch_inherit_mcp,
        branch_router_enabled=branch_router_enabled,
        branch_max_active_routers=branch_max_active_routers,
        branch_router_debounce_ms=branch_router_debounce_ms,
        branch_prune_policy=branch_prune_policy,
        branch_verifier_timeout_seconds=branch_verifier_timeout_seconds,
        branch_verifier_max_turns=branch_verifier_max_turns,
        branch_verifier_token_limit=branch_verifier_token_limit,
        branch_require_review_items=branch_require_review_items,
        branch_require_verifier_checks=branch_require_verifier_checks,
    )


def load_model_price_overrides(path: Path | None = None) -> tuple[ModelPrice, ...]:
    """Read only the normal TOML pricing table, without model credentials or networking."""
    return _parse_pricing(_load_config_file(config_path() if path is None else path))


def load_settings(
    *,
    env: Mapping[str, str] | None = None,  # 开头的 * 让这些参数只能按名字传入
    path: Path | None = None,
    require_model: bool = True,
) -> Settings:
    """加载配置。优先级：环境变量 > 配置文件 > 默认值。

    显示名称例外：设置界面保存的 ~/.xsgent/identity.json 介于环境变量与配置文件之间。
    ``require_model=False`` 时允许暂时没有 API key 或可用模型来源（桌面端首次启动先用
    Web 设置界面配置，不直接报错退出）。
    """
    env = os.environ if env is None else env  # 默认用进程真实的环境变量
    path = config_path() if path is None else path  # 默认用标准配置路径
    file_cfg = _load_config_file(path)  # 先把配置文件读进字典

    default, saved = load_provider_store()
    api_key = default.get("api_key") or _pick(env, API_KEY_ENV, file_cfg, "api_key")
    providers = merge_providers(_parse_providers(file_cfg), saved)
    if require_model and not api_key and not any(provider.enabled for provider in providers):
        # 顶层没有 key、也没有配别的模型来源：无法调用模型，直接报错
        raise ConfigError(
            "未配置 API key：请设置环境变量 XSGENT_API_KEY（或 OPENAI_API_KEY），"
            f"或在 {path} 中写入 api_key（也可以用 [providers.<id>] 配置其他模型来源）"
        )
    api = _pick(env, API_ENV, file_cfg, "api", DEFAULT_API_KIND)
    if api not in API_KINDS:
        raise ConfigError(f"api 只能是 {' / '.join(API_KINDS)}，收到：{api}")
    try:
        reasoning_effort = normalize_reasoning_effort(
            _pick(env, REASONING_EFFORT_ENV, file_cfg, "reasoning_effort")
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    base_url = _pick(env, BASE_URL_ENV, file_cfg, "base_url", DEFAULT_BASE_URL)
    model = _pick(env, MODEL_ENV, file_cfg, "model", DEFAULT_MODEL)
    max_context_tokens_explicit = (
        any(env.get(name, "").strip() for name in MAX_CONTEXT_TOKENS_ENV)
        or "max_context_tokens" in file_cfg
    )
    max_context_tokens = _pick_int(
        env, MAX_CONTEXT_TOKENS_ENV, file_cfg, "max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS
    )
    context_ratio_profile = _parse_ratio_profile(file_cfg.get("context_ratio_profile"))
    model_context_profiles = parse_model_context_profiles(file_cfg.get("model_context_profiles"))
    orchestration = parse_orchestration(file_cfg.get("orchestration"))
    privacy_proxy = parse_privacy_proxy(file_cfg.get("privacy_proxy"))
    compact_keep_tokens_explicit = (
        any(env.get(name, "").strip() for name in COMPACT_KEEP_TOKENS_ENV)
        or "compact_keep_tokens" in file_cfg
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
    max_turns = _pick_int(env, MAX_TURNS_ENV, file_cfg, "max_turns", DEFAULT_MAX_TURNS)
    subagent_max_turns = _pick_int(
        env,
        SUBAGENT_MAX_TURNS_ENV,
        file_cfg,
        "subagent_max_turns",
        DEFAULT_SUBAGENT_MAX_TURNS,
    )
    llm_max_retries = _pick_int(
        env, LLM_MAX_RETRIES_ENV, file_cfg, "llm_max_retries", DEFAULT_LLM_MAX_RETRIES
    )
    llm_timeout_seconds = _pick_int(
        env, LLM_TIMEOUT_ENV, file_cfg, "llm_timeout_seconds", DEFAULT_LLM_TIMEOUT_SECONDS
    )
    command_timeout_seconds = _pick_int(
        env,
        COMMAND_TIMEOUT_ENV,
        file_cfg,
        "command_timeout_seconds",
        DEFAULT_COMMAND_TIMEOUT_SECONDS,
    )
    judge_model = _pick(env, JUDGE_MODEL_ENV, file_cfg, "judge_model")
    instructions_clean_threshold = _pick_clean_threshold(env, file_cfg)
    instructions_clean_model = _pick(
        env, INSTRUCTIONS_CLEAN_MODEL_ENV, file_cfg, "instructions_clean_model"
    )
    aux_models = _parse_aux_models(
        env,
        file_cfg,
        judge_model=judge_model,
        instructions_clean_model=instructions_clean_model,
    )
    additional_dirs = _parse_additional_dirs(env, file_cfg)
    raw_reasoning_off = file_cfg.get("reasoning_off_value")
    if raw_reasoning_off is None:
        reasoning_off_value: str | None = None
    elif not isinstance(raw_reasoning_off, str):
        raise ConfigError("reasoning_off_value 必须是字符串")
    else:
        reasoning_off_value = raw_reasoning_off.strip()
    checkpoints_raw = env.get("XSGENT_CHECKPOINTS", file_cfg.get("checkpoints", True))
    checkpoints = str(checkpoints_raw).strip().lower() not in ("0", "false", "no", "off")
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
    subagent_model_raw = _pick(env, SUBAGENT_MODEL_ENV, file_cfg, "subagent_model")
    try:
        subagent_model = (
            normalize_model_name(subagent_model_raw, "subagent_model")
            if subagent_model_raw
            else None
        )
        subagent_reasoning_effort = normalize_reasoning_effort(
            _pick(env, SUBAGENT_REASONING_EFFORT_ENV, file_cfg, "subagent_reasoning_effort")
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    inherit_mcp_raw = env.get(
        SUBAGENT_INHERIT_MCP_ENV[0],
        file_cfg.get("subagent_inherit_mcp", DEFAULT_SUBAGENT_INHERIT_MCP),
    )
    subagent_inherit_mcp = str(inherit_mcp_raw).strip().lower() in ("1", "true", "yes", "on")
    _branch_cfg = _parse_branch_settings(
        env=env,
        file_cfg=file_cfg,
        max_active_subagents=max_active_subagents,
        max_subagent_depth=max_subagent_depth,
        subagent_max_turns=subagent_max_turns,
        subagent_timeout_seconds=subagent_timeout_seconds,
        subagent_model=subagent_model,
        subagent_reasoning_effort=subagent_reasoning_effort,
        subagent_inherit_mcp=subagent_inherit_mcp,
    )
    max_active_branches = _branch_cfg.max_active_branches
    max_branch_depth = _branch_cfg.max_branch_depth
    max_idle_branches = _branch_cfg.max_idle_branches
    branch_max_turns = _branch_cfg.branch_max_turns
    branch_timeout_seconds = _branch_cfg.branch_timeout_seconds
    branch_model = _branch_cfg.branch_model
    branch_reasoning_effort = _branch_cfg.branch_reasoning_effort
    branch_router_model = _branch_cfg.branch_router_model
    branch_router_effort = _branch_cfg.branch_router_effort
    branch_default_context = _branch_cfg.branch_default_context
    branch_inherit_mcp = _branch_cfg.branch_inherit_mcp
    branch_router_enabled = _branch_cfg.branch_router_enabled
    branch_max_active_routers = _branch_cfg.branch_max_active_routers
    branch_router_debounce_ms = _branch_cfg.branch_router_debounce_ms
    branch_prune_policy = _branch_cfg.branch_prune_policy
    branch_verifier_timeout_seconds = _branch_cfg.branch_verifier_timeout_seconds
    branch_verifier_max_turns = _branch_cfg.branch_verifier_max_turns
    branch_verifier_token_limit = _branch_cfg.branch_verifier_token_limit
    branch_require_review_items = _branch_cfg.branch_require_review_items
    branch_require_verifier_checks = _branch_cfg.branch_require_verifier_checks

    def _policy_mode(name: str, env_key: str) -> str:
        fallback = POLICY_DEFAULT_MODES.get(name, DEFAULT_POLICY_MODE)
        raw_mode = env.get(env_key, file_cfg.get(name, fallback))
        mode = str(raw_mode).strip().lower()
        if mode not in POLICY_MODES:
            raise ConfigError(f"{name} 只能是 {' / '.join(POLICY_MODES)}，收到：{mode!r}")
        return mode

    branch_budget_mode = _policy_mode("branch_budget_mode", BRANCH_BUDGET_MODE_ENV[0])
    file_hint_mode = _policy_mode("file_hint_mode", FILE_HINT_MODE_ENV[0])
    read_budget_mode = _policy_mode("read_budget_mode", READ_BUDGET_MODE_ENV[0])
    request_guard_mode = _policy_mode("request_guard_mode", REQUEST_GUARD_MODE_ENV[0])
    claim_gate_mode = _policy_mode("claim_gate_mode", CLAIM_GATE_MODE_ENV[0])
    effort_policy_mode = _policy_mode("effort_policy_mode", EFFORT_POLICY_MODE_ENV[0])
    extension_raw = env.get(
        BRANCH_BUDGET_EXTENSION_ENABLED_ENV[0],
        file_cfg.get("branch_budget_extension_enabled", False),
    )
    branch_budget_extension_enabled = str(extension_raw).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    branch_budget_extension_seconds = _pick_int(
        env,
        BRANCH_BUDGET_EXTENSION_SECONDS_ENV,
        file_cfg,
        "branch_budget_extension_seconds",
        DEFAULT_BRANCH_BUDGET_EXTENSION_SECONDS,
    )
    if not 1 <= branch_budget_extension_seconds <= 600:
        raise ConfigError(
            "branch_budget_extension_seconds 必须在 1..600 之间，"
            f"收到：{branch_budget_extension_seconds}"
        )
    branch_budget_hard_cap_seconds = _pick_int(
        env,
        BRANCH_BUDGET_HARD_CAP_SECONDS_ENV,
        file_cfg,
        "branch_budget_hard_cap_seconds",
        DEFAULT_BRANCH_BUDGET_HARD_CAP_SECONDS,
    )
    if branch_budget_hard_cap_seconds < 0:
        raise ConfigError(
            f"branch_budget_hard_cap_seconds 必须为非负整数，收到：{branch_budget_hard_cap_seconds}"
        )
    request_guard_no_progress_seconds = _pick_nonneg_float_config(
        env,
        REQUEST_GUARD_NO_PROGRESS_SECONDS_ENV,
        file_cfg,
        "request_guard_no_progress_seconds",
        DEFAULT_REQUEST_GUARD_NO_PROGRESS_SECONDS,
    )
    request_guard_absolute_cap_seconds = _pick_nonneg_float_config(
        env,
        REQUEST_GUARD_ABSOLUTE_CAP_SECONDS_ENV,
        file_cfg,
        "request_guard_absolute_cap_seconds",
        DEFAULT_REQUEST_GUARD_ABSOLUTE_CAP_SECONDS,
    )
    post_apply_raw = env.get(
        WORKTREE_POST_APPLY_CMD_ENV[0], file_cfg.get("worktree_post_apply_cmd")
    )
    post_apply_text = str(post_apply_raw).strip() if post_apply_raw is not None else ""
    worktree_post_apply_cmd = post_apply_text or None
    max_parallel_tools = _pick_int(
        env,
        MAX_PARALLEL_TOOLS_ENV,
        file_cfg,
        "max_parallel_tools",
        DEFAULT_MAX_PARALLEL_TOOLS,
    )
    defer_builtin_raw = env.get(
        "XSGENT_DEFER_BUILTIN_TOOLS",
        file_cfg.get("defer_builtin_tools", True),
    )
    defer_builtin_tools = str(defer_builtin_raw).strip().lower() in ("1", "true", "yes", "on")
    tool_exposure_profile = (
        str(env.get("XSGENT_TOOL_EXPOSURE_PROFILE", file_cfg.get("tool_exposure_profile", "full")))
        .strip()
        .lower()
    )
    if tool_exposure_profile not in ("full", "compact"):
        raise ConfigError("tool_exposure_profile 仅支持 full / compact")
    groups_raw = env.get("XSGENT_DEFERRED_TOOL_GROUPS", file_cfg.get("deferred_tool_groups", ()))
    if isinstance(groups_raw, str):
        raw_groups = [item.strip() for item in groups_raw.split(",") if item.strip()]
    elif isinstance(groups_raw, (list, tuple)):
        raw_groups = [str(item).strip() for item in groups_raw if str(item).strip()]
    else:
        raw_groups = []
    unknown_groups = [g for g in raw_groups if g not in TOOL_DISCOVERY_GROUPS]
    if unknown_groups:
        raise ConfigError(
            f"deferred_tool_groups 包含未知组：{', '.join(unknown_groups)}"
            f"（可用：{', '.join(TOOL_DISCOVERY_GROUPS)}）"
        )
    deferred_tool_groups = tuple(dict.fromkeys(raw_groups))
    structured_max_attempts = _pick_int(
        env,
        STRUCTURED_MAX_ATTEMPTS_ENV,
        file_cfg,
        "structured_max_attempts",
        DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    )
    pricing = _parse_pricing(file_cfg)
    web_search = _parse_web_search(
        env,
        file_cfg,
        store_cfg=load_web_search_store(),
        providers=providers,
        default_api_key=api_key,
        default_base_url=base_url or DEFAULT_BASE_URL,
        default_api=api,
    )
    auto_review = _parse_auto_review(env, file_cfg)
    name_cfg = {**file_cfg, **load_identity()}
    agent_name_raw = _pick(env, AGENT_NAME_ENV, name_cfg, "agent_name", DEFAULT_AGENT_NAME)
    user_name_raw = _pick(env, USER_NAME_ENV, name_cfg, "user_name", DEFAULT_USER_NAME)
    model_picker = _parse_model_picker(file_cfg)
    mcp_servers = _parse_mcp_servers(file_cfg)
    plugins = _parse_plugins(file_cfg)
    permissions = _parse_permissions(file_cfg)
    mcp_startup_grace_seconds = _pick_nonneg_float_config(
        env,
        MCP_STARTUP_GRACE_ENV,
        file_cfg,
        "mcp_startup_grace_seconds",
        DEFAULT_MCP_STARTUP_GRACE_SECONDS,
    )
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
        api_key=SecretStr(api_key or ""),
        api_key_name=default.get("api_key_name", ""),
        base_url=base_url,
        api=api,
        providers=providers,
        reasoning_effort=reasoning_effort,
        reasoning_off_value=reasoning_off_value,
        model=model,
        max_context_tokens=max_context_tokens,
        max_context_tokens_explicit=max_context_tokens_explicit,
        context_ratio_profile=context_ratio_profile,
        model_context_profiles=model_context_profiles,
        orchestration=orchestration,
        privacy_proxy=privacy_proxy,
        compact_keep_tokens=compact_keep_tokens,
        compact_keep_tokens_explicit=compact_keep_tokens_explicit,
        goal_max_rounds=goal_max_rounds,
        max_turns=max_turns,
        subagent_max_turns=subagent_max_turns,
        llm_max_retries=llm_max_retries,
        llm_timeout_seconds=llm_timeout_seconds,
        command_timeout_seconds=command_timeout_seconds,
        aux_models=aux_models,
        additional_dirs=additional_dirs,
        judge_model=aux_models.judge or judge_model,
        instructions_clean_threshold=instructions_clean_threshold,
        instructions_clean_model=aux_models.instructions_clean or instructions_clean_model,
        checkpoints=checkpoints,
        max_subagent_depth=max_subagent_depth,
        max_active_subagents=max_active_subagents,
        subagent_timeout_seconds=subagent_timeout_seconds,
        subagent_model=subagent_model,
        subagent_reasoning_effort=subagent_reasoning_effort,
        subagent_inherit_mcp=subagent_inherit_mcp,
        max_active_branches=max_active_branches,
        max_branch_depth=max_branch_depth,
        max_idle_branches=max_idle_branches,
        branch_max_turns=branch_max_turns,
        branch_timeout_seconds=branch_timeout_seconds,
        branch_model=branch_model,
        branch_reasoning_effort=branch_reasoning_effort,
        branch_default_context=branch_default_context,
        branch_inherit_mcp=branch_inherit_mcp,
        branch_router_enabled=branch_router_enabled,
        branch_router_model=branch_router_model,
        branch_router_effort=branch_router_effort,
        branch_max_active_routers=branch_max_active_routers,
        branch_router_debounce_ms=branch_router_debounce_ms,
        branch_prune_policy=branch_prune_policy,
        branch_verifier_timeout_seconds=branch_verifier_timeout_seconds,
        branch_verifier_max_turns=branch_verifier_max_turns,
        branch_verifier_token_limit=branch_verifier_token_limit,
        branch_require_review_items=branch_require_review_items,
        branch_require_verifier_checks=branch_require_verifier_checks,
        branch_budget_mode=branch_budget_mode,
        file_hint_mode=file_hint_mode,
        read_budget_mode=read_budget_mode,
        request_guard_mode=request_guard_mode,
        claim_gate_mode=claim_gate_mode,
        effort_policy_mode=effort_policy_mode,
        branch_budget_extension_enabled=branch_budget_extension_enabled,
        branch_budget_extension_seconds=branch_budget_extension_seconds,
        branch_budget_hard_cap_seconds=branch_budget_hard_cap_seconds,
        request_guard_no_progress_seconds=request_guard_no_progress_seconds,
        request_guard_absolute_cap_seconds=request_guard_absolute_cap_seconds,
        worktree_post_apply_cmd=worktree_post_apply_cmd,
        max_parallel_tools=max_parallel_tools,
        defer_builtin_tools=defer_builtin_tools,
        tool_exposure_profile="compact" if tool_exposure_profile == "compact" else "full",
        deferred_tool_groups=deferred_tool_groups,
        structured_max_attempts=structured_max_attempts,
        pricing=pricing,
        web_search=web_search,
        auto_review=auto_review,
        media=MediaSettings.model_validate(file_cfg["media"])
        if isinstance(file_cfg.get("media"), dict)
        else MediaSettings(),
        agent_name=agent_name,
        user_name=user_name,
        model_picker=model_picker,
        mcp_servers=mcp_servers,
        mcp_startup_grace_seconds=mcp_startup_grace_seconds,
        plugins=plugins,
        permissions=permissions,
    )
