"""检查：只改了两处，其余内容逐字不变。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import fail, passed, read, task_dir

original = (task_dir() / "files" / "config" / "settings.ini").read_text(encoding="utf-8")
expected = original.replace("debug = true", "debug = false").replace(
    "max_connections = 10\ntimeout = 30", "max_connections = 64\ntimeout = 30"
)
actual = read("config/settings.ini")
if actual.rstrip("\n") != expected.rstrip("\n"):
    import difflib

    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(), actual.splitlines(), "expected", "actual", lineterm=""
        )
    )
    fail(f"settings.ini 与预期不一致：\n{diff}")
passed()
