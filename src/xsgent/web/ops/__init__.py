"""Web 层 7 个域的操作模块：统一在导入时把 67 个 op 注册进 OpRouter。"""

from __future__ import annotations

from xsgent.web.ops import (
    audit,
    files,
    remote,
    schedules,
    sessions,
    settings,
    turns,
)
from xsgent.web.protocol import OpRouter


def build_router() -> OpRouter:
    """构造包含全部 67 个操作的注册表。"""
    router = OpRouter()
    for module in (sessions, turns, files, settings, remote, schedules, audit):
        module.register(router)
    return router
