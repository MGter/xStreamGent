"""检查：测试在正确实现上通过，并能抓住每一个变异体（有 bug 的实现）。"""

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, python, same_as_original, task_dir

same_as_original("interval.py")
if not (WORKSPACE / "tests" / "test_interval.py").is_file():
    fail("缺少 tests/test_interval.py")
code, out = python("-m", "unittest", "discover", "-s", "tests")
if code != 0:
    fail(f"测试在正确实现上失败：\n{out[-1500:]}")
if "Ran 0 tests" in out:
    fail("没有发现任何测试")
survivors = []
for mutant in sorted((task_dir() / "mutants").glob("*.py")):
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "work"
        shutil.copytree(WORKSPACE, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        shutil.copy(mutant, copy / "interval.py")
        code, _ = python("-m", "unittest", "discover", "-s", "tests", cwd=copy)
        if code == 0:
            survivors.append(mutant.stem)
if survivors:
    fail(f"这些有 bug 的实现没有被测试发现：{', '.join(survivors)}")
passed()
