"""检查：用隐藏的测试程序编译并运行 parse_duration。"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, run, same_as_original, task_dir

same_as_original("duration.h")
with tempfile.TemporaryDirectory() as tmp:
    binary = str(Path(tmp) / "test_duration")
    code, out = run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-I",
            str(WORKSPACE),
            str(task_dir() / "test_duration.c"),
            str(WORKSPACE / "duration.c"),
            "-o",
            binary,
        ]
    )
    if code != 0:
        fail(f"编译失败：\n{out[-1500:]}")
    code, out = run([binary])
    if code != 0:
        fail(f"测试失败：\n{out[-1500:]}")
passed()
