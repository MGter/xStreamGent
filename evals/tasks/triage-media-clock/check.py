"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "A": ("wrap", ["F01", "F02"]),
    "B": ("reorder", ["F03", "F04"]),
    "C": ("unknown", ["F05", "F06"]),
})
