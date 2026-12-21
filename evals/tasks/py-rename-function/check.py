"""检查：fetch_data 不再出现，load_records 已定义，程序输出不变。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import fail, no_match, passed, python, read

no_match(r"\bfetch_data\b", "**/*.py")
if "def load_records(" not in read("inventory/store.py"):
    fail("inventory/store.py 里没有 def load_records(")
code, out = python("main.py")
if code != 0 or out.strip().splitlines() != ["items=4", "total=36", "low=pear,plum"]:
    fail(f"main.py 输出不对（退出码 {code}）：\n{out[-1500:]}")
code, out = python("-c", "from inventory.report import load_records")
if code != 0:
    fail("inventory.report 里应当可以导入 load_records（导入语句也要改名）")
passed()
