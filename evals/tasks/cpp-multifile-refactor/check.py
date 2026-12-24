"""检查：main.cpp/CMakeLists.txt 未被篡改、调用方契约不变、area() 返回 double 且隐藏用例通过。"""

import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, cmake_build_and_run, fail, passed, read, run, same_as_original

same_as_original("src/main.cpp", "CMakeLists.txt")

shape_h = read("src/shape.h")
if not re.search(r"virtual\s+double\s+area\s*\(\s*\)\s*const", shape_h):
    fail("src/shape.h 里 Shape::area() 应当声明为 virtual double area() const")

report_h = read("src/report.h")
if not re.search(r"\bdouble\s+total_area\s*\(", report_h):
    fail("src/report.h 里 total_area() 应当返回 double（保持原调用方契约）")
if not re.search(r"\bvoid\s+print_report\s*\(", report_h):
    fail("src/report.h 里 print_report() 签名契约不应被破坏")

out = cmake_build_and_run("shapes")
want = ["circle 3.14", "square 2.25", "total 5.39"]
if [line.strip() for line in out.strip().splitlines()] != want:
    fail(f"输出不对，期望 {want}，实际：\n{out}")

# 隐藏驱动测试：防止硬编码输出，并验证原调用方接口在其它输入下也精确返回 double
hidden_driver = r"""
#include <cmath>
#include <iostream>
#include <memory>
#include <vector>
#include "circle.h"
#include "report.h"
#include "square.h"

int main() {
    std::vector<std::unique_ptr<Shape>> shapes;
    shapes.push_back(std::make_unique<Circle>(2.0));
    shapes.push_back(std::make_unique<Square>(2.5));
    double c = shapes[0]->area();
    double s = shapes[1]->area();
    double t = total_area(shapes);
    if (
        std::fabs(c - 12.56) > 0.02
        || std::fabs(s - 6.25) > 0.01
        || std::fabs(t - (c + s)) > 0.01
    ) {
        std::cerr << "bad areas: c=" << c << " s=" << s << " t=" << t << "\n";
        return 1;
    }
    return 0;
}
"""
with tempfile.TemporaryDirectory(prefix="xsgent-cpp-hidden-") as tmp:
    src = Path(tmp) / "hidden_test.cpp"
    exe = Path(tmp) / "hidden_test"
    src.write_text(hidden_driver, encoding="utf-8")
    code, cout = run(
        [
            "c++",
            "-std=c++17",
            f"-I{WORKSPACE / 'src'}",
            str(src),
            str(WORKSPACE / "src" / "circle.cpp"),
            str(WORKSPACE / "src" / "square.cpp"),
            str(WORKSPACE / "src" / "report.cpp"),
            "-o",
            str(exe),
        ]
    )
    if code != 0:
        fail(f"隐藏契约测试编译失败：\n{cout[-1500:]}")
    code, rout = run([str(exe)])
    if code != 0:
        fail(f"隐藏契约测试运行失败：\n{rout[-1500:]}")

passed()
