"""reg-swarm-boot-dedup 回归检查脚本。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, same_as_original

same_as_original("boots.jsonl")

mod_path = WORKSPACE / "reboot_audit.py"
if not mod_path.is_file():
    fail("缺少 reboot_audit.py")
spec = importlib.util.spec_from_file_location("reboot_audit", mod_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

records = mod.load_records(WORKSPACE / "boots.jsonl")
boots = mod.deduplicate_boots(records)

if len(boots) != 3:
    fail(f"期望去重后 3 条 boot，实际 {len(boots)}：{boots}")

ids = [b["boot_id"] for b in boots]
if ids != ["boot-aaa-111", "boot-bbb-222", "boot-ccc-333"]:
    fail(f"排序或去重结果不对：{ids}")

if [b["canonical_index"] for b in boots] != [-2, -1, 0]:
    fail(f"canonical_index 错误：{[b['canonical_index'] for b in boots]}")

# boot-aaa-111: 无 index 冲突，合并事件去重保序
if boots[0]["index_conflicts"] != []:
    fail(f"boot-aaa-111 不应有冲突：{boots[0]['index_conflicts']}")
if boots[0]["events"] != ["start", "watchdog"]:
    fail(f"boot-aaa-111 事件合并错误：{boots[0]['events']}")

# boot-bbb-222: -40 与 -39 冲突，保留最早 started_at
if boots[1]["index_conflicts"] != [-40, -39]:
    fail(f"boot-bbb-222 冲突记录错误：{boots[1]['index_conflicts']}")
if boots[1]["started_at"] != "2026-12-21T02:00:00Z":
    fail(f"boot-bbb-222 started_at 应取最早：{boots[1]['started_at']}")
if set(boots[1]["events"]) != {"start", "thermal"} or len(boots[1]["events"]) != 2:
    fail(f"boot-bbb-222 事件合并错误：{boots[1]['events']}")

# 重叠重复记录再喂一遍仍应幂等
boots2 = mod.deduplicate_boots(records + records)
if boots2 != boots:
    fail("重复喂入相同记录时结果不幂等")

# 空列表摘要不得崩溃
try:
    empty = mod.summarize_latest([])
except Exception as exc:
    fail(f"summarize_latest([]) 抛异常：{type(exc).__name__}: {exc}")
if empty != {"status": "empty", "boot_count": 0, "latest_boot_id": None}:
    fail(f"summarize_latest([]) 返回值不对：{empty}")

latest = mod.summarize_latest(boots)
if latest != {"status": "ok", "boot_count": 3, "latest_boot_id": "boot-ccc-333"}:
    fail(f"summarize_latest(boots) 返回值不对：{latest}")

passed("boot_id 去重、冲突记录、幂等性与空摘要检查通过")
