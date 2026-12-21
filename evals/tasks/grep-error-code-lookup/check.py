"""检查：ANSWER 行是定义 E4721 的文件路径。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import answer_line, fail, passed

value = answer_line()
if value is None:
    fail("回答里没有 ANSWER: 行")
normalized = value.replace("\\", "/").removeprefix("./")
if normalized != "services/orders/worker.py":
    fail(f"路径不对：{value!r}")
passed()
