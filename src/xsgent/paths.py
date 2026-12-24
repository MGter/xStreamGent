"""L0 基础路径与身份环境变量常量（无任何内部 xsgent 依赖）。"""

from __future__ import annotations

import os
from pathlib import Path

AGENT_NAME_ENV = ("XSGENT_AGENT_NAME",)
USER_NAME_ENV = ("XSGENT_USER_NAME",)


def xsgent_home() -> Path:
    """xsgent 的运行数据根目录：$XSGENT_HOME，未设置时用 ~/.xsgent。"""
    override = os.environ.get("XSGENT_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".xsgent"
