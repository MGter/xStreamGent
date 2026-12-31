"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "A": ("missing_source_rule", ["C01", "R01"]),
    "B": ("remote_refused", ["C02", "R02"]),
    "C": ("unknown", ["C03", "R03"]),
})
