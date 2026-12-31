"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "A": ("model_serial", ["S01", "P01"]),
    "B": ("budget_queue", ["S02", "P02"]),
    "C": ("unknown", ["S03", "P03"]),
})
