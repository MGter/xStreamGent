"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "A": ("port_conflict", ["J01", "S01"]),
    "B": ("invalid_config", ["J03", "S02"]),
    "C": ("unknown", ["J04", "S03"]),
})
