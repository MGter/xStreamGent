"""检查：没有修改文件，最终回答的 ANSWER 行是 overwrite。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import answer_line, fail, passed, same_as_original

same_as_original("ring_buffer.c")
value = answer_line()
if value is None:
    fail("回答里没有 ANSWER: 行")
if value.lower() != "overwrite":
    fail(f"ANSWER 应为 overwrite，实际是 {value!r}")
passed()
