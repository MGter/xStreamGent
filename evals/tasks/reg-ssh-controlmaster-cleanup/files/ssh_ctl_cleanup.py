"""SSH ControlMaster socket 清理工具（含已知 pkill -f 自杀回归缺陷）。"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any


def cleanup_control_sockets(
    ctl_dir: str | Path,
    target_host: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, list[str]]:
    """错误实现：使用 pkill -f 匹配命令行，容易触发自杀且会波及无关主机。"""
    runner(
        ["pkill", "-f", f"ssh.*ControlPath={ctl_dir}/ssh-ctl"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {"exited": [], "removed": [], "skipped": []}
