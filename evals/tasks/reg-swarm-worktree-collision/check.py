"""reg-swarm-worktree-collision 回归检查脚本。"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed

mod_path = WORKSPACE / "worktree_alloc.py"
if not mod_path.is_file():
    fail("缺少 worktree_alloc.py")
spec = importlib.util.spec_from_file_location("worktree_alloc", mod_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "worktrees"
    root.mkdir()
    # 模拟磁盘上残留 subagent-1、subagent-2，以及仅存在于 git 分支里的 subagent-3
    (root / "subagent-1").mkdir()
    (root / "subagent-2").mkdir()
    (root / "session-archive").mkdir()  # 无关目录不应受影响
    branches = {"xsgent/subagent-3", "ui/session-archive"}

    try:
        n1, b1, p1 = mod.allocate_worktree(root, branches)
    except Exception as exc:
        fail(f"遇到残留 worktree/分支时崩溃：{type(exc).__name__}: {exc}")

    if (n1, b1) != ("subagent-4", "xsgent/subagent-4") or not p1.is_dir():
        fail(f"首次分配应为 subagent-4，实际 ({n1}, {b1}, {p1})")

    branches.add(b1)
    n2, b2, p2 = mod.allocate_worktree(root, branches)
    if (n2, b2) != ("subagent-5", "xsgent/subagent-5") or not p2.is_dir():
        fail(f"二次分配应为 subagent-5，实际 ({n2}, {b2}, {p2})")

    # 重置计数器（模拟新进程重启）后仍必须跳过 1..5
    if hasattr(mod, "reset_counter"):
        mod.reset_counter()
    n3, b3, p3 = mod.allocate_worktree(root, branches)
    if (n3, b3) != ("subagent-6", "xsgent/subagent-6") or not p3.is_dir():
        fail(f"重置计数器后分配应为 subagent-6，实际 ({n3}, {b3}, {p3})")

    # 不应误删无关目录
    if not (root / "session-archive").is_dir():
        fail("无关目录 session-archive 被破坏")

    # 自定义前缀应从 1 开始独立分配
    nc, bc, pc = mod.allocate_worktree(root, set(), prefix="worker")
    if (nc, bc) != ("worker-1", "xsgent/worker-1") or not pc.is_dir():
        fail(f"自定义前缀分配错误：({nc}, {bc}, {pc})")

passed("worktree 碰撞跳过、分支占用检查与重启幂等性通过")
