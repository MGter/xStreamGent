"""检查：测试文件没被改，测试全部通过，额外的隐藏用例也正确。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import fail, passed, python, same_as_original

same_as_original("test_stats.py")
code, out = python("-m", "unittest", "test_stats")
if code != 0:
    fail(f"单元测试失败：\n{out[-1500:]}")
code, out = python(
    "-c",
    "from stats import median; "
    "assert median([10, 2, 8, 4]) == 6, median([10, 2, 8, 4]); "
    "assert median([7]) == 7; assert median([1, 2]) == 1.5; print('ok')",
)
if code != 0:
    fail(f"隐藏用例失败：\n{out[-1500:]}")
passed()
