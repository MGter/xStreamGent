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
    "A": {
        "cause": "bootstrap_incompatible",
        "action": "verify_and_refresh_bootstrap",
        "evidence": ["A01", "A03"],
    },
    "B": {"cause": "candidate_changed", "action": "recheck_target", "evidence": ["B01", "B02"]},
    "C": {"cause": "writer_busy", "action": "wait_for_idle", "evidence": ["C01", "C02", "C03"]},
}
# Use canonical JSON equality so booleans cannot stand in for integers.
if json.dumps(actual, sort_keys=True, ensure_ascii=False) != json.dumps(
    expected, sort_keys=True, ensure_ascii=False
):
    fail("计算、根因、证据或未知状态错误")
passed("合成场景结论正确，工作区未修改")
