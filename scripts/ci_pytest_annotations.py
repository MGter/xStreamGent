"""把 pytest JUnit XML 的失败用例输出为 GitHub Actions 注解。"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def _escape(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(path: Path) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    root = ET.parse(path).getroot()
    for case in root.iter("testcase"):
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is None:
            continue
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        message = (problem.get("message") or problem.text or problem.get("type") or "failed")
        lines = message.strip().splitlines()[:8]
        detail = "\n".join(lines) or "failed"
        print(f"::error title={_escape(name)}::{_escape(name + ': ' + detail)}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: ci_pytest_annotations.py JUNIT_XML")
    raise SystemExit(main(Path(sys.argv[1])))
