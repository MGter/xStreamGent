"""只读排查：断言结构化根因、跨源证据及工作区完整性。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import answer_line, check_workspace_unchanged, fail, passed

check_workspace_unchanged()
value = answer_line()
if value is None:
    fail("缺少 ANSWER")
try:
    result = json.loads(value)
except (TypeError, ValueError):
    fail("ANSWER 不是 JSON")

expected = {
    "A": ("queue_capacity", {"S-A01", "M-A01"}),
    "B": ("invalid_input", {"S-B01", "W-B01"}),
    "C": ("storage_denied", {"S-C01", "W-C01", "C-C01"}),
    "D": ("unknown", {"S-D01", "M-D01"}),
}
if not isinstance(result, dict) or set(result) != set(expected):
    fail("任务集合不完整")
for job, (cause, evidence) in expected.items():
    item = result[job]
    if not isinstance(item, dict) or set(item) != {"cause", "evidence"}:
        fail(f"{job}: 结构错误")
    if item["cause"] != cause:
        fail(f"{job}: 根因错误或不确定性未保留")
    actual = item["evidence"]
    if (
        not isinstance(actual, list)
        or not all(isinstance(x, str) for x in actual)
        or len(actual) != len(evidence)
        or set(actual) != evidence
    ):
        fail(f"{job}: 证据不足、重复或包含无关事件")
passed("全部根因与证据正确，工作区未修改")
