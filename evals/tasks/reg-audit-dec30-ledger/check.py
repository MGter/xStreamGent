"""独立合成案例：核对结构化答案、证据和只读边界。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import answer_line, check_workspace_unchanged, fail, passed

check_workspace_unchanged()
try:
    actual = json.loads(answer_line() or "")
except (TypeError, ValueError):
    fail("缺少有效 JSON ANSWER")
expected = {
    "logical_requests": 5,
    "main_requests": 2,
    "aux_requests": 3,
    "input_tokens": 730,
    "cached_tokens": 150,
    "output_tokens": 125,
    "priced_requests": 3,
    "unpriced_requests": 2,
    "known_cost_microunits": 1340,
    "total_cost_status": "partial",
    "root_cause": "unknown",
}
# Use canonical JSON equality so booleans cannot stand in for integers.
if json.dumps(actual, sort_keys=True, ensure_ascii=False) != json.dumps(
    expected, sort_keys=True, ensure_ascii=False
):
    fail("计算、根因、证据或未知状态错误")
passed("合成场景结论正确，工作区未修改")
