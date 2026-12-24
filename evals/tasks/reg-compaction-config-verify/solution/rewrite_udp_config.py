"""UDP 配置回环改写工具（参考解）。"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any


def rewrite_to_loopback(config: dict[str, Any]) -> dict[str, Any]:
    """深拷贝并将全部输入输出端点改写为 127.0.0.1 回环 UDP，保留全部节目元数据。"""
    result = copy.deepcopy(config)
    for section in ("input_array", "output_array"):
        for item in result.get(section, []):
            port = item.get("port")
            if not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError(f"无效端口：{port!r}")
            item["ip"] = "127.0.0.1"
            item.pop("local_ip", None)
            item.pop("iface", None)
    return result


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
