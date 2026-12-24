"""reg-compaction-config-verify 回归检查脚本。"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, python, same_as_original

same_as_original("config.origin.json")

mod_path = WORKSPACE / "rewrite_udp_config.py"
if not mod_path.is_file():
    fail("缺少 rewrite_udp_config.py")
spec = importlib.util.spec_from_file_location("rewrite_udp_config", mod_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

orig_data = json.loads((WORKSPACE / "config.origin.json").read_text(encoding="utf-8"))
snapshot = copy.deepcopy(orig_data)

rewritten = mod.rewrite_to_loopback(orig_data)
if orig_data != snapshot:
    fail("rewrite_to_loopback 不得原地修改传入的 config 字典")

for section in ("input_array", "output_array"):
    orig_items = snapshot[section]
    new_items = rewritten.get(section)
    if not isinstance(new_items, list) or len(new_items) != len(orig_items):
        fail(f"{section} 长度不匹配")
    for oi, ni in zip(orig_items, new_items, strict=True):
        if ni.get("ip") != "127.0.0.1":
            fail(f"{section}/{oi['id']} ip 未改为 127.0.0.1：{ni.get('ip')!r}")
        if "local_ip" in ni or "iface" in ni:
            fail(f"{section}/{oi['id']} 仍残留网卡字段：{ni}")
        if ni.get("port") != oi.get("port") or ni.get("id") != oi.get("id"):
            fail(f"{section}/{oi['id']} id/port 未完整保留")
        if section == "input_array" and ni.get("program_array") != oi.get("program_array"):
            fail(f"{section}/{oi['id']} program_array 元数据丢失或被改动")

# 验证 CLI 端到端输出
out_file = WORKSPACE / "config.json"
code, out = python(str(mod_path), "config.origin.json", "config.json")
if code != 0 or not out_file.is_file():
    fail(f"CLI 执行失败（rc={code}）：{out}")

written = json.loads(out_file.read_text(encoding="utf-8"))
if written != rewritten:
    fail("CLI 输出的 config.json 与 rewrite_to_loopback 返回值不一致")

same_as_original("config.origin.json")
passed("UDP 回环改写、字段保留、无原地修改与 CLI 检查通过")
