"""SignalRouter 轻量默认常量叶子模块（PR-3a，避免静态加载 router/engine）。"""

from __future__ import annotations

DEFAULT_MAX_ACTIVE_ROUTERS = 2
DEFAULT_ROUTER_DEBOUNCE_MS = 800
DEFAULT_ROUTER_EFFORT = "low"
DEFAULT_ROUTER_TIMEOUT_SECONDS = 30.0
DEFAULT_ROUTER_COOLDOWN_SECONDS = 5.0
DEFAULT_ROUTER_MAX_ATTEMPTS = 2

HIGH_PRIORITY_SIGNAL_KINDS: frozenset[str] = frozenset({"falsified", "blocker"})
HIGH_VALUE_TRUNK_KINDS: frozenset[str] = frozenset({"falsified", "blocker", "pivot"})
