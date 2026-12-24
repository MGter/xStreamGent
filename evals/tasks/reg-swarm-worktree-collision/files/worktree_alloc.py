"""子代理 worktree 分配器（含已知碰撞回归缺陷）。"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

_counter = 0


def reset_counter() -> None:
    global _counter
    _counter = 0


def allocate_worktree(
    worktrees_root: str | Path,
    existing_branches: Iterable[str] = (),
    *,
    prefix: str = "subagent",
) -> tuple[str, str, Path]:
    """错误实现：只依赖进程内计数器，不检查磁盘已有目录和分支名。"""
    global _counter
    _counter += 1
    root = Path(worktrees_root)
    root.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}-{_counter}"
    branch = f"xsgent/{name}"
    path = root / name
    path.mkdir(exist_ok=False)
    return name, branch, path
