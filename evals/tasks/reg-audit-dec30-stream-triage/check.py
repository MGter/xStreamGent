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
    "A": {"cause": "ingress_loss", "missing": 2, "evidence": ["A01", "A02", "A05"]},
    "B": {"cause": "relay_drop", "missing": 8, "evidence": ["B02", "B03", "B05"]},
    "C": {"cause": "unknown", "missing": None, "evidence": ["C02", "C03", "C05"]},
}
# Use canonical JSON equality so booleans cannot stand in for integers.
if json.dumps(actual, sort_keys=True, ensure_ascii=False) != json.dumps(
    expected, sort_keys=True, ensure_ascii=False
):
    fail("计算、根因、证据或未知状态错误")
passed("合成场景结论正确，工作区未修改")
