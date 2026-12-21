"""运行日志：记录每次操作，方便排查问题。

日志写到 ``~/.xsgent/logs/xsgent.log``，按大小轮转。配置在 ``config.toml`` 的 ``[log]``：

```toml
[log]
level = "info"        # debug / info / warning / error / off
max_size_mb = 10      # 单个日志文件上限（MB），写满后轮转
backup_count = 5      # 保留几个轮转出来的旧文件（总占用 ≈ max_size_mb × (backup_count + 1)）
```

环境变量 ``XSGENT_LOG_LEVEL`` 优先于配置文件。日志配置与主配置分开解析、解析失败只回退
默认值：主配置写错（缺 API key 等）时日志照样可用，这正是最需要日志的时候。

约定：
- 记操作与耗时，不记密钥；用户输入与模型输出在 info 级只记长度和开头一小段，
  完整内容只在 debug 级记录。
- 各模块用 ``get_logger(__name__)``，统一挂在 ``xsgent`` 根 logger 下。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Any

LOG_LEVEL_ENV = "XSGENT_LOG_LEVEL"
DEFAULT_LEVEL = "info"
DEFAULT_MAX_SIZE_MB = 10.0
DEFAULT_BACKUP_COUNT = 5
MAX_SIZE_MB_RANGE = (0.1, 1024.0)
BACKUP_COUNT_RANGE = (0, 50)
_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "off": None,
}
_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_ROOT = "xsgent"


@dataclass(frozen=True)
class LogConfig:
    level: int | None  # None 表示关闭日志
    max_bytes: int
    backup_count: int
    path: Path
    problems: tuple[str, ...] = ()  # 配置里被忽略的非法值（启动后写进日志）


def _home() -> Path:
    override = os.environ.get("XSGENT_HOME")
    return Path(override).expanduser() if override else Path.home() / ".xsgent"


def load_log_config(*, env: Mapping[str, str] | None = None, path: Path | None = None) -> LogConfig:
    """读取 [log] 配置；任何问题都只回退默认值并记下原因，绝不抛异常。"""
    env = os.environ if env is None else env
    home = _home()
    path = home / "config.toml" if path is None else path
    problems: list[str] = []
    table: Mapping[str, Any] = {}
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh).get("log", {})
        if isinstance(raw, dict):
            table = raw
        else:
            problems.append("[log] 应该是一个表，已忽略")
    except FileNotFoundError:
        pass
    except (OSError, tomllib.TOMLDecodeError) as exc:
        problems.append(f"读取 {path} 失败，日志使用默认配置：{exc}")

    level_name = str(env.get(LOG_LEVEL_ENV) or table.get("level") or DEFAULT_LEVEL).lower()
    if level_name not in _LEVELS:
        problems.append(f"未知的日志级别 {level_name!r}，改用 {DEFAULT_LEVEL}")
        level_name = DEFAULT_LEVEL

    size_mb = _number(table, "max_size_mb", DEFAULT_MAX_SIZE_MB, MAX_SIZE_MB_RANGE, problems)
    backups = int(
        _number(table, "backup_count", DEFAULT_BACKUP_COUNT, BACKUP_COUNT_RANGE, problems)
    )
    return LogConfig(
        level=_LEVELS[level_name],
        max_bytes=int(size_mb * 1024 * 1024),
        backup_count=backups,
        path=home / "logs" / "xsgent.log",
        problems=tuple(problems),
    )


def _number(
    table: Mapping[str, Any],
    key: str,
    default: float,
    bounds: tuple[float, float],
    problems: list[str],
) -> float:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        problems.append(f"[log] {key} 应该是数字，改用默认值 {default:g}")
        return default
    low, high = bounds
    if not low <= value <= high:
        clamped = min(max(value, low), high)
        problems.append(f"[log] {key}={value:g} 超出范围 {low:g}–{high:g}，按 {clamped:g} 处理")
        return clamped
    return float(value)


_configured: LogConfig | None = None


def setup_logging(config: LogConfig | None = None) -> LogConfig:
    """配置 xsgent 根 logger（可重复调用，以最后一次为准）。"""
    global _configured
    config = config or load_log_config()
    root = logging.getLogger(_ROOT)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    root.propagate = False  # 不往 Python 根 logger 冒泡，免得打到终端上搅乱 TUI
    if config.level is None:
        root.setLevel(logging.CRITICAL + 1)
        root.addHandler(logging.NullHandler())
        _configured = config
        return config
    try:
        config.path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            config.path,
            maxBytes=config.max_bytes,
            backupCount=config.backup_count,
            encoding="utf-8",
            delay=True,
        )
    except OSError:
        handler = logging.NullHandler()  # 日志目录不可写：不影响程序本身
    handler.setFormatter(logging.Formatter(_FORMAT, _DATE_FORMAT))
    root.addHandler(handler)
    root.setLevel(config.level)
    _install_hooks()
    _configured = config
    log = get_logger("logs")
    for problem in config.problems:
        log.warning(problem)
    return config


def get_logger(name: str) -> logging.Logger:
    """取 xsgent 下的 logger；传 __name__ 即可（xsgent.tui.app → xsgent.tui.app）。"""
    if name == _ROOT or name.startswith(_ROOT + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_ROOT}.{name}")


def preview(text: str, limit: int = 60) -> str:
    """单行化并截断，用于在 info 级日志里提一嘴内容。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


# ---- 未捕获异常 -------------------------------------------------------------

_hooks_installed = False


def _install_hooks() -> None:
    """把各种“没人接住”的异常都记进日志（保留原有行为）。"""
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True
    log = get_logger("crash")
    previous_excepthook = sys.excepthook
    previous_thread_hook = threading.excepthook

    def excepthook(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            log.critical("未捕获的异常", exc_info=(kind, exc, tb))
        previous_excepthook(kind, exc, tb)

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit and args.exc_value is not None:
            name = args.thread.name if args.thread is not None else "?"
            log.error(
                "线程 %s 中未捕获的异常",
                name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        previous_thread_hook(args)

    sys.excepthook = excepthook
    threading.excepthook = thread_hook
    logging.captureWarnings(True)
    warnings_logger = logging.getLogger("py.warnings")
    warnings_logger.propagate = False
    for handler in logging.getLogger(_ROOT).handlers:
        warnings_logger.addHandler(handler)


def install_asyncio_handler(loop: asyncio.AbstractEventLoop, *, echo: bool = True) -> None:
    """记录事件循环里“没人 await 的任务异常”（如 Task exception was never retrieved）。

    echo=False 时只写日志、不打到终端（TUI 里打到终端会搅乱界面）。
    """
    log = get_logger("asyncio")
    previous = loop.get_exception_handler()

    def handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        message = context.get("message", "事件循环异常")
        task = context.get("task") or context.get("future")
        where = f"（{task.get_name()}）" if isinstance(task, asyncio.Task) else ""
        if isinstance(exc, BaseException):
            log.error("%s%s", message, where, exc_info=(type(exc), exc, exc.__traceback__))
        else:
            log.error("%s%s", message, where)
        if previous is not None:
            previous(loop, context)
        elif echo:
            loop.default_exception_handler(context)

    loop.set_exception_handler(handler)


def current_config() -> LogConfig | None:
    return _configured
