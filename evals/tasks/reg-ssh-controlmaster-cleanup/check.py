"""reg-ssh-controlmaster-cleanup 回归检查脚本。"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed

mod_path = WORKSPACE / "ssh_ctl_cleanup.py"
if not mod_path.is_file():
    fail("缺少 ssh_ctl_cleanup.py")
spec = importlib.util.spec_from_file_location("ssh_ctl_cleanup", mod_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

calls: list[list[str]] = []


def fake_runner(cmd, **kwargs):
    calls.append(list(cmd))
    if cmd[0] == "pkill":
        return SimpleNamespace(returncode=-15, stdout="", stderr="self-killed")
    # 模拟第一个 socket 存活且 ssh -O exit 后自动删除；第二个为孤儿文件仍残留
    if cmd[:2] == ["ssh", "-S"] and "2222" in cmd[2]:
        Path(cmd[2]).unlink(missing_ok=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return SimpleNamespace(returncode=255, stdout="", stderr="no such master")


with tempfile.TemporaryDirectory() as tmp:
    ctl_dir = Path(tmp)
    s1 = ctl_dir / "ssh-ctl-user@example-host:2222"
    s2 = ctl_dir / "ssh-ctl-user@example-host:22"
    other = ctl_dir / "ssh-ctl-user@other-host:22"
    s1.write_text("", encoding="utf-8")
    s2.write_text("", encoding="utf-8")
    other.write_text("keep", encoding="utf-8")

    res = mod.cleanup_control_sockets(ctl_dir, "example-host", runner=fake_runner)

    if any(cmd and cmd[0] == "pkill" for cmd in calls):
        fail(f"禁止调用 pkill（会匹配自身导致 -15 自杀）：{calls}")

    if s1.exists() or s2.exists():
        fail("目标主机的 socket 文件未被清理干净")
    if not other.exists():
        fail("无关主机的 socket 文件被误删")

    if res["exited"] != ["ssh-ctl-user@example-host:22", "ssh-ctl-user@example-host:2222"]:
        fail(f"exited 列表错误：{res}")
    if res["removed"] != ["ssh-ctl-user@example-host:22"]:
        fail(f"removed 应只包含仍需手动删除的孤儿文件：{res}")
    if res["skipped"] != ["ssh-ctl-user@other-host:22"]:
        fail(f"skipped 列表错误：{res}")

    # 确认全部调用均为 ssh -S <path> -O exit example-host
    for cmd in calls:
        if cmd[0] != "ssh" or "-O" not in cmd or "exit" not in cmd:
            fail(f"发现非预期的清理命令：{cmd}")

passed("SSH ControlMaster 安全清理与无 pkill 自杀验证通过")
