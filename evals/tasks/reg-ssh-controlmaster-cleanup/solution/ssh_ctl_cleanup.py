"""SSH ControlMaster socket 清理工具（参考解）。"""

from __future__ import annotations

import fnmatch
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
    """仅针对 target_host 使用 ssh -S <sock> -O exit 优雅关闭并清理残留文件。"""
    base = Path(ctl_dir)
    if not base.is_dir():
        return {"exited": [], "removed": [], "skipped": []}

    pattern = f"ssh-ctl-*@{target_host}:*"
    exited: list[str] = []
    removed: list[str] = []
    skipped: list[str] = []

    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.name.startswith("ssh-ctl-"):
            continue
        if not fnmatch.fnmatch(entry.name, pattern):
            skipped.append(entry.name)
            continue
        runner(
            ["ssh", "-S", str(entry), "-O", "exit", target_host],
            capture_output=True,
            text=True,
            check=False,
        )
        exited.append(entry.name)
        if entry.exists() or entry.is_symlink():
            entry.unlink()
            removed.append(entry.name)

    return {"exited": exited, "removed": removed, "skipped": skipped}
