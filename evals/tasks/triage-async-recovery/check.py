"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "B": ("committed", ["J01", "S01"]),
    "C": ("recoverable", ["J02", "S02"]),
    "A": ("unknown", ["J03", "S03"]),
})
