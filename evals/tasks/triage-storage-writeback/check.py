"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "C": ("capacity_exhausted", ["A01", "D01"]),
    "A": ("writeback_wait", ["A02", "D02"]),
    "B": ("unknown", ["A03", "D03"]),
})
