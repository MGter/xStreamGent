"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "B": ("stale_mux_socket", ["S01", "P01"]),
    "C": ("authentication_rejected", ["S02", "P02"]),
    "A": ("unknown", ["S03", "P03"]),
})
