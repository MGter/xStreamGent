"""检查：空样本的平均值为 0.0，其他行为不变。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import fail, passed, python

code, out = python(
    "-c",
    "from app.metrics import average, summarize\n"
    "assert average([]) == 0.0\n"
    "assert average([1.0, 2.0]) == 1.5\n"
    "s = summarize({'errors': [], 'cpu': [0.5, 1.5]})\n"
    "assert s['errors'] == {'avg': 0.0, 'p95': 0.0}, s\n"
    "assert s['cpu']['avg'] == 1.0, s\n"
    "print('ok')\n",
)
if code != 0:
    fail(f"修复不完整：\n{out[-1500:]}")
passed()
