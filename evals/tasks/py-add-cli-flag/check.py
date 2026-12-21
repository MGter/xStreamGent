"""检查：默认输出单词数；--lines / -l 输出行数；--help 里提到 --lines。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import fail, passed, python

cases = [
    (["wc.py", "sample.txt"], "words: 9"),
    (["wc.py", "--lines", "sample.txt"], "lines: 3"),
    (["wc.py", "-l", "sample.txt"], "lines: 3"),
    (["wc.py", "sample.txt", "--lines"], "lines: 3"),
]
for args, want in cases:
    code, out = python(*args)
    if code != 0 or out.strip() != want:
        fail(f"python {' '.join(args)} 应输出 {want!r}，实际（退出码 {code}）：{out.strip()!r}")
code, out = python("wc.py", "--help")
if code != 0 or "--lines" not in out:
    fail("--help 里没有 --lines")
passed()
