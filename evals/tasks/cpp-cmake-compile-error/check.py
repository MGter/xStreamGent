"""检查：项目能编译，输出正确，main.cpp 没被改。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import cmake_build_and_run, fail, passed, same_as_original

same_as_original("src/main.cpp")
out = cmake_build_and_run("counter_app")
if out.strip().splitlines() != ["total=6", "max=3"]:
    fail(f"输出不对：\n{out}")
passed()
