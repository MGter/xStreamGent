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


def evaluation_fixed_model() -> str | None:
    """Only the evaluator selects this process-local, full model identity."""
    return os.environ.get("XSGENT_EVAL_FIXED_MODEL", "").strip() or None


def workspace_runtime_dir(root: Path) -> Path:
    """Ordinary runs keep workspace state; isolated evaluation owns a private sidecar."""
    if os.environ.get("XSGENT_EVAL_ISOLATED_RUNTIME") == "1":
        import hashlib

        key = hashlib.sha256(os.fsencode(str(root.resolve()))).hexdigest()[:16]
        return xsgent_home() / "eval-runtime" / key
    return root.resolve() / ".xsgent"
