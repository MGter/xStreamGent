"""Original C++ engineering exercise; visible and private contract tests."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import cpp_engineering_check

cpp_engineering_check(
    allowed_modify={'src/aggregate.cpp', 'src/validate.cpp'},
    sources=('src/validate.cpp', 'src/aggregate.cpp'),
)
