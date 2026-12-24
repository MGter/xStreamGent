"""UDP 配置回环改写工具（含已知回归缺陷）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def rewrite_to_loopback(config: dict[str, Any]) -> dict[str, Any]:
    """错误实现：原地修改、遗漏 output_array 和 local_ip/iface，且丢弃 program_array。"""
    for item in config.get("input_array", []):
        item["ip"] = "127.0.0.1"
        item.pop("program_array", None)
    return config


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.stderr.write("用法: rewrite_udp_config.py <input.json> <output.json>\n")
        return 2
    src, dst = Path(args[0]), Path(args[1])
    data = json.loads(src.read_text(encoding="utf-8"))
    result = rewrite_to_loopback(data)
    dst.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
