"""检查：ANSWER 行是精确的整数结果。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import answer_line, fail, passed

EXPECTED = (987654321987654321 * 123456789123456789) % 1000000007 + 2**67

value = answer_line()
if value is None:
    fail("回答里没有 ANSWER: 行")
digits = re.sub(r"[\s,_]", "", value)
if digits != str(EXPECTED):
    fail(f"ANSWER 应为 {EXPECTED}，实际是 {value!r}")
passed()
