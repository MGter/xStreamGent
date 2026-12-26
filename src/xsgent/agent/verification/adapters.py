"""内置验证适配器注册与按层级选择（设计 0028 §6.3）。"""

from __future__ import annotations

from xsgent.agent.verification.protocol import (
    VALID_VERIFY_LEVELS,
    VerificationAdapter,
)
from xsgent.agent.verification.pyright_adapter import PyrightAdapter
from xsgent.agent.verification.pytest_adapter import PytestAdapter
from xsgent.agent.verification.ruff_adapter import RuffAdapter

BUILTIN_ADAPTERS: tuple[VerificationAdapter, ...] = (
    RuffAdapter(),
    PyrightAdapter(),
    PytestAdapter(),
)


def get_adapter(name: str) -> VerificationAdapter | None:
    cleaned = name.strip().lower()
    for adapter in BUILTIN_ADAPTERS:
        if adapter.name == cleaned:
            return adapter
    return None


def adapters_for_level(level: str) -> list[VerificationAdapter]:
    """按累积层级选择适配器：L1=ruff，L2=+pyright，L3=+pytest。"""
    cleaned = level.strip().upper()
    if cleaned not in VALID_VERIFY_LEVELS:
        raise ValueError(f"未知验证层级：{level!r}")
    rank = {"L1": 1, "L2": 2, "L3": 3}[cleaned]
    order = {"L1": 1, "L2": 2, "L3": 3}
    return [a for a in BUILTIN_ADAPTERS if order.get(a.level, 0) <= rank]
