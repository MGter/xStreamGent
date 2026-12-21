"""检查：area() 返回 double，程序输出精确面积。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import cmake_build_and_run, fail, passed, read

if not re.search(r"virtual\s+double\s+area\s*\(\s*\)\s*const", read("src/shape.h")):
    fail("src/shape.h 里 Shape::area() 应当声明为 virtual double area() const")
out = cmake_build_and_run("shapes")
want = ["circle 3.14", "square 2.25", "total 5.39"]
if [line.strip() for line in out.strip().splitlines()] != want:
    fail(f"输出不对，期望 {want}，实际：\n{out}")
passed()
