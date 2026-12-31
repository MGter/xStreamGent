"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "C": ("transport_interrupted", ["U01", "E01"]),
    "A": ("tool_read_denied", ["U02", "E02"]),
    "B": ("unknown", ["U03", "E03"]),
})
