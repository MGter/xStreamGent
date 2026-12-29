"""子进程环境白名单构造器（0036 S1：控制面与模型执行面环境隔离）。

原则：
1. 默认采用正向 allowlist，绝不把父进程全量 ``os.environ`` 隐式透传给模型触发的子进程。
2. 即使显式传入 ``extra_allowlist``，命中凭据/控制面黑名单模式的变量仍被拒绝。
3. 诊断结果只记录 profile、允许键名与丢弃数量，绝不记录或打印任何环境变量值。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

EnvProfile = Literal["model_exec", "toolchain", "lsp", "search", "launcher"]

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

# 控制面/凭据兜底黑名单片段（无论是否在 extra_allowlist 中，模型目标环境一律剥离）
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

# 非严格模式下保留给常规工具链的 HOME（严格隔离模式下由 private_home 覆盖）
_HOME_KEYS: frozenset[str] = frozenset({"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"})

# 允许的前缀（仅非秘密本地化变量）
_ALLOWED_PREFIXES: tuple[str, ...] = ("LC_",)


def is_secret_env_key(key: str) -> bool:
    """判断环境变量名是否属于凭据或控制面敏感变量。"""
    upper = key.upper()
    if any(upper.startswith(prefix) for prefix in _SECRET_PREFIXES):
        return True
    return any(sub in upper for sub in _SECRET_SUBSTRINGS)


@dataclass(frozen=True)
class EnvBuildResult:
    """净化后的子进程环境与脱敏诊断（不含任何值）。"""

    env: dict[str, str]
    profile: EnvProfile
    allowed_keys: tuple[str, ...]
    dropped_count: int
    secret_like_dropped: int

    def diagnostics(self) -> dict[str, object]:
        """返回可安全写入遥测/日志的诊断摘要（绝不包含环境变量值）。"""
        return {
            "profile": self.profile,
            "allowed_count": len(self.allowed_keys),
            "dropped_count": self.dropped_count,
            "secret_like_dropped": self.secret_like_dropped,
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
    - 命中凭据/控制面模式的键始终被过滤（即使出现在 ``extra_allowlist`` 中）。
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
        if clean and not is_secret_env_key(clean):
            allowed_upper.add(clean.upper())

    result_by_fold: dict[str, tuple[str, str]] = {}
    dropped_count = 0
    secret_like_dropped = 0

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
            for hkey in (("HOME", "USERPROFILE") if win else ("HOME",)):
                fold = hkey.casefold() if win else hkey
                result_by_fold[fold] = (hkey, home_str)
            if win:
                for drop_key in ("HOMEDRIVE", "HOMEPATH"):
                    result_by_fold.pop(drop_key.casefold(), None)

    # 受控显式覆盖（同样禁止注入含 NUL 或凭据键）
    if overrides:
        for raw_key, raw_val in overrides.items():
            key = str(raw_key)
            val = str(raw_val)
            if not _is_valid_kv(key, val) or is_secret_env_key(key):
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
    )


def build_launcher_env(
    *,
    base_env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> dict[str, str]:
    """构造可信沙箱启动器（bwrap / helper）所需的最小环境，同样不透传用户凭据。"""
    return build_target_env(
        profile="launcher",
        base_env=base_env,
        strict_home=True,
        is_windows=is_windows,
    ).env
