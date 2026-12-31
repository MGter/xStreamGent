"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "A": ("proxy_not_forwarded", ["T01", "I01"]),
    "B": ("signature_rejected", ["T02", "I02"]),
    "C": ("unknown", ["T03", "I03"]),
})
