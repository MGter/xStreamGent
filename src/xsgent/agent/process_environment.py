"""子进程环境白名单构造器（0036 S1：控制面与执行面环境分级隔离）。

原则：
1. 默认采用正向 allowlist，绝不把父进程全量 ``os.environ`` 隐式透传给子进程。
2. 按信任分级明确区分：
   - **目标环境（``build_target_env``）**：模型直接或间接触发的进程（``model_exec`` /
     ``toolchain`` / ``lsp`` / ``search`` / ``hook`` / ``media``），严格剥离凭据、
     控制面变量与动态加载器劫持变量；``overrides`` 受显式安全边界约束，不能绕过
     ``strict_home``、``env_tmp_dir``、凭据黑名单或控制面隔离。
   - **启动器环境（``build_launcher_env``）**：宿主机工具启动器（``launcher`` /
     ``ssh_launcher`` / ``container`` / ``host_readonly``），按最小必需能力放行特定
     启动器变量（如 ``ssh_launcher`` 仅放行 SSH agent 变量，``container`` 仅放行
     Docker 连接变量），但仍一律剥离所有 LLM/云凭据与控制面密钥。
3. 诊断结果只记录 profile、允许键名、拒绝覆盖键名与丢弃数量，绝不记录或打印任何值。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

TargetEnvProfile = Literal["model_exec", "toolchain", "lsp", "search", "hook", "media"]
LauncherEnvProfile = Literal["launcher", "ssh_launcher", "container", "host_readonly"]
EnvProfile = Literal[
    "model_exec",
    "toolchain",
    "lsp",
    "search",
    "hook",
    "media",
    "launcher",
    "ssh_launcher",
    "container",
    "host_readonly",
]

IS_WINDOWS = sys.platform == "win32"

# POSIX 通用非秘密运行时白名单（含非秘密 TLS CA 与激活虚拟环境/工具链路径）
_BASE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "CLICOLOR",
        "COLUMNS",
        "LINES",
        "SHELL",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        # 非秘密证书路径与基础运行时编码/缓存配置
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "UV_PYTHON",
        "UV_CACHE_DIR",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "GOPATH",
        "GOMODCACHE",
        "GOCACHE",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "PIP_NO_INPUT",
        "CI",
    }
)

# Windows 系统必需环境变量（按大写比对，防止缺失导致 CreateProcess/cmd 异常）
_WINDOWS_SYSTEM_ALLOWLIST: frozenset[str] = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "SYSTEMDRIVE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PROGRAMDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
    }
)

# 启动器专属最小放行键（仅 build_launcher_env 对应 profile 允许，绝不进入模型目标环境）
_LAUNCHER_PROFILE_ALLOWLIST: dict[LauncherEnvProfile, frozenset[str]] = {
    "launcher": frozenset(),
    "ssh_launcher": frozenset(
        {
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "SSH_ASKPASS",
            "SSH_ASKPASS_REQUIRE",
            "DISPLAY",
            "HOME",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
        }
    ),
    "container": frozenset(
        {
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_PROFILES",
            "HOME",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
        }
    ),
    "host_readonly": frozenset(
        {
            "GIT_OPTIONAL_LOCKS",
            "HOME",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
        }
    ),
}

# 控制面/凭据兜底黑名单片段（无论是否在 extra_allowlist/overrides 中，目标环境一律剥离）
_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "API_KEY",
    "APIKEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "AUTH_SOCK",
    "SSH_AGENT",
    "COOKIE",
    "BEARER",
)

_SECRET_PREFIXES: tuple[str, ...] = (
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_API_",
    "DEEPSEEK_",
    "OPENROUTER_",
    "XSGENT_API_",
    "XSGENT_AUTH_",
    "XSGENT_WEB_TOKEN",
    "AWS_ACCESS_",
    "AWS_SECRET_",
    "AWS_SESSION_",
    "AZURE_CLIENT_",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "DOCKER_AUTH",
    "SSH_AUTH_",
)

# 危险运行时劫持/注入变量（严禁经 overrides 或 extra_allowlist 注入目标环境）
_DANGEROUS_INJECTION_KEYS: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
        "BASH_ENV",
        "ENV",
        "IFS",
        "GIT_SSH_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_EDITOR",
        "CORE_EDITOR",
    }
)

# 非严格模式下保留给常规工具链的 HOME（严格隔离模式下由 private_home 覆盖）
_HOME_KEYS: frozenset[str] = frozenset({"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"})
_TMP_KEYS: frozenset[str] = frozenset({"TMPDIR", "TEMP", "TMP"})

# hook 目标环境仅允许这两项控制面元数据键经 overrides 传入
_HOOK_METADATA_KEYS: frozenset[str] = frozenset({"XSGENT_HOOK_EVENT", "XSGENT_HOOK_NAME"})

# 允许的前缀（仅非秘密本地化变量）
_ALLOWED_PREFIXES: tuple[str, ...] = ("LC_",)


def is_secret_env_key(key: str) -> bool:
    """判断环境变量名是否属于凭据或控制面敏感变量。"""
    upper = key.upper()
    if any(upper.startswith(prefix) for prefix in _SECRET_PREFIXES):
        return True
    return any(sub in upper for sub in _SECRET_SUBSTRINGS)


def _is_blocked_target_override(
    key: str,
    *,
    profile: EnvProfile,
    strict_home: bool,
    has_private_home: bool,
    has_env_tmp_dir: bool,
) -> bool:
    """判断 overrides 中的键是否试图放宽隔离或注入控制面/劫持变量。"""
    upper = key.upper()
    if is_secret_env_key(key):
        return True
    if upper in _DANGEROUS_INJECTION_KEYS:
        return True
    if upper.startswith("XSGENT_"):
        return not (profile == "hook" and upper in _HOOK_METADATA_KEYS)
    if (strict_home or has_private_home) and upper in _HOME_KEYS:
        return True
    return bool(has_env_tmp_dir and upper in _TMP_KEYS)


@dataclass(frozen=True)
class EnvBuildResult:
    """净化后的子进程环境与脱敏诊断（不含任何值）。"""

    env: dict[str, str]
    profile: EnvProfile
    allowed_keys: tuple[str, ...]
    dropped_count: int
    secret_like_dropped: int
    rejected_override_keys: tuple[str, ...] = ()

    def diagnostics(self) -> dict[str, object]:
        """返回可安全写入遥测/日志的诊断摘要（绝不包含环境变量值）。"""
        return {
            "profile": self.profile,
            "allowed_count": len(self.allowed_keys),
            "dropped_count": self.dropped_count,
            "secret_like_dropped": self.secret_like_dropped,
            "rejected_override_keys": list(self.rejected_override_keys),
        }


def _is_valid_kv(key: str, value: str) -> bool:
    return bool(key) and "\x00" not in key and "\x00" not in value and "=" not in key


def build_target_env(
    *,
    profile: EnvProfile = "model_exec",
    base_env: Mapping[str, str] | None = None,
    env_tmp_dir: Path | str | None = None,
    private_home: Path | str | None = None,
    strict_home: bool = False,
    extra_allowlist: Sequence[str] = (),
    overrides: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> EnvBuildResult:
    """按正向白名单构造模型执行面子进程环境变量。

    - 不会修改父进程 ``os.environ``。
    - 命中凭据/控制面/动态加载器劫持模式的键始终被过滤（即使在 ``extra_allowlist`` 或
      ``overrides`` 中）。
    - ``strict_home`` 或 ``env_tmp_dir`` 生效时，禁止通过 ``overrides`` 覆盖被隔离的
      ``HOME``/``TMP*`` 键。
    - Windows 下按大小写折叠去重，保留系统运行必需键。
    """
    win = IS_WINDOWS if is_windows is None else is_windows
    source = os.environ if base_env is None else base_env

    allowed_upper = set(_BASE_ALLOWLIST)
    if win:
        allowed_upper |= _WINDOWS_SYSTEM_ALLOWLIST
    if not strict_home and private_home is None:
        allowed_upper |= _HOME_KEYS
    for extra in extra_allowlist:
        clean = str(extra).strip()
        upper = clean.upper()
        if (
            clean
            and not is_secret_env_key(clean)
            and upper not in _DANGEROUS_INJECTION_KEYS
            and not upper.startswith("XSGENT_")
            and not ((strict_home or private_home is not None) and upper in _HOME_KEYS)
        ):
            allowed_upper.add(upper)

    result_by_fold: dict[str, tuple[str, str]] = {}
    dropped_count = 0
    secret_like_dropped = 0
    rejected_overrides: list[str] = []

    for raw_key, raw_val in source.items():
        key = str(raw_key)
        val = str(raw_val)
        if not _is_valid_kv(key, val):
            dropped_count += 1
            continue
        if is_secret_env_key(key):
            dropped_count += 1
            secret_like_dropped += 1
            continue
        upper = key.upper()
        if (
            upper in _DANGEROUS_INJECTION_KEYS
            or upper.startswith("XSGENT_")
            or ((strict_home or private_home is not None) and upper in _HOME_KEYS)
        ):
            dropped_count += 1
            continue
        permitted = upper in allowed_upper or any(upper.startswith(p) for p in _ALLOWED_PREFIXES)
        if not permitted:
            dropped_count += 1
            continue
        fold = key.casefold() if win else key
        result_by_fold[fold] = (key, val)

    # 覆盖隔离临时目录
    if env_tmp_dir is not None:
        tmp_str = str(env_tmp_dir)
        if "\x00" not in tmp_str:
            for tmp_key in ("TMPDIR", "TEMP", "TMP"):
                fold = tmp_key.casefold() if win else tmp_key
                result_by_fold[fold] = (tmp_key, tmp_str)

    # 覆盖私有 HOME（严格隔离时绝不继承宿主 HOME）
    if private_home is not None:
        home_str = str(private_home)
        if "\x00" not in home_str:
            for hkey in ("HOME", "USERPROFILE") if win else ("HOME",):
                fold = hkey.casefold() if win else hkey
                result_by_fold[fold] = (hkey, home_str)
            if win:
                for drop_key in ("HOMEDRIVE", "HOMEPATH"):
                    result_by_fold.pop(drop_key.casefold(), None)

    # 受控显式覆盖：严禁覆盖凭据、控制面、劫持变量及受保护隔离路径
    if overrides:
        for raw_key, raw_val in overrides.items():
            key = str(raw_key)
            val = str(raw_val)
            if not _is_valid_kv(key, val) or _is_blocked_target_override(
                key,
                profile=profile,
                strict_home=strict_home,
                has_private_home=private_home is not None,
                has_env_tmp_dir=env_tmp_dir is not None,
            ):
                rejected_overrides.append(key)
                continue
            fold = key.casefold() if win else key
            result_by_fold[fold] = (key, val)

    env = {k: v for k, v in result_by_fold.values()}
    return EnvBuildResult(
        env=env,
        profile=profile,
        allowed_keys=tuple(sorted(env.keys())),
        dropped_count=dropped_count,
        secret_like_dropped=secret_like_dropped,
        rejected_override_keys=tuple(sorted(set(rejected_overrides))),
    )


def build_launcher_env(
    *,
    profile: LauncherEnvProfile = "launcher",
    base_env: Mapping[str, str] | None = None,
    overrides: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> dict[str, str]:
    """构造宿主机可信启动器（bwrap / helper / ssh / docker / 只读 git）的最小环境。

    - 与模型目标环境严格区分：仅按 ``profile`` 放行该启动器必需的最小宿主机变量；
    - 仍然一律剥离 LLM/云 API Key 与 ``XSGENT_*`` 控制面变量。
    """
    win = IS_WINDOWS if is_windows is None else is_windows
    source = os.environ if base_env is None else base_env
    extra_keys = _LAUNCHER_PROFILE_ALLOWLIST[profile]
    allowed_upper = set(_BASE_ALLOWLIST) | set(extra_keys)
    if win:
        allowed_upper |= _WINDOWS_SYSTEM_ALLOWLIST

    result_by_fold: dict[str, tuple[str, str]] = {}
    for raw_key, raw_val in source.items():
        key = str(raw_key)
        val = str(raw_val)
        if not _is_valid_kv(key, val):
            continue
        upper = key.upper()
        # 即使在启动器里也严禁透传非该 profile 显式声明的凭据或控制面变量
        if upper not in extra_keys and (
            is_secret_env_key(key)
            or upper in _DANGEROUS_INJECTION_KEYS
            or upper.startswith("XSGENT_")
        ):
            continue
        permitted = upper in allowed_upper or any(upper.startswith(p) for p in _ALLOWED_PREFIXES)
        if not permitted:
            continue
        fold = key.casefold() if win else key
        result_by_fold[fold] = (key, val)

    if overrides:
        for raw_key, raw_val in overrides.items():
            key = str(raw_key)
            val = str(raw_val)
            upper = key.upper()
            if (
                not _is_valid_kv(key, val)
                or is_secret_env_key(key)
                or upper in _DANGEROUS_INJECTION_KEYS
                or upper.startswith("XSGENT_")
                or upper not in allowed_upper
            ):
                continue
            fold = key.casefold() if win else key
            result_by_fold[fold] = (key, val)

    return {k: v for k, v in result_by_fold.values()}
