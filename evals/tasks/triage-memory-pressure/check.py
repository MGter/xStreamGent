"""只读合成排障答案与证据检查。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import check_triage_answer

check_triage_answer({
    "B": ("cgroup_oom", ["J01", "M01"]),
    "C": ("operator_stop", ["J02", "M02"]),
    "A": ("unknown", ["J03", "M03"]),
})
