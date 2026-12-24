"""子代理 worktree 分配器（参考解）。"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path


def reset_counter() -> None:
    """保留兼容接口。"""


def allocate_worktree(
    worktrees_root: str | Path,
    existing_branches: Iterable[str] = (),
    *,
    prefix: str = "subagent",
) -> tuple[str, str, Path]:
    """跳过已存在目录与已占用分支名，原子创建最小可用编号的 worktree 目录。"""
    root = Path(worktrees_root)
    root.mkdir(parents=True, exist_ok=True)
    taken_branches = set(existing_branches)

    n = 1
    while True:
        name = f"{prefix}-{n}"
        branch = f"xsgent/{name}"
        path = root / name
        if path.exists() or branch in taken_branches:
            n += 1
            continue
        try:
            path.mkdir(exist_ok=False)
        except FileExistsError:
            n += 1
            continue
        return name, branch, path
