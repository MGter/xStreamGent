"""用 uv run python -m xsgent.agent.magpie_prices 同步本机 Magpie 价格，审计只读快照。"""

from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

from xsgent.config import ModelPrice


def _path() -> Path:
    return Path.home() / ".cache/xsgent/magpie-prices.json"


def parse_prices(data: list[dict[str, Any]]) -> dict[str, ModelPrice]:
    def rate(raw: Any) -> float:
        if isinstance(raw, bool):
            raise ValueError
        n = float(raw) * 1_000_000
        if not math.isfinite(n) or n < 0:
            raise ValueError
        return n

    prices = {}
    for item in data:
        model, p = item.get("id"), item.get("pricing")
        if not isinstance(model, str) or not model or not isinstance(p, dict):
            continue
        try:
            cached = p.get("input_cache_read")
            prices[model] = ModelPrice(
                model=model,
                input_per_million=rate(p["prompt"]),
                output_per_million=rate(p["completion"]),
                cached_input_per_million=rate(cached) if cached is not None else None,
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return prices


@lru_cache(maxsize=1)
def _read(path: Path, mtime: int) -> dict[str, ModelPrice]:
    return {
        p.model: p
        for p in map(ModelPrice.model_validate, json.loads(path.read_text(encoding="utf-8")))
    }


def magpie_prices() -> dict[str, ModelPrice]:
    path = _path()
    try:
        return _read(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, TypeError):
        return {}


if __name__ == "__main__":
    from http.client import HTTPConnection

    conn = HTTPConnection("127.0.0.1", 3425, timeout=5)
    try:
        conn.request("GET", "/v1/models")
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"Magpie HTTP {response.status}")
        prices = parse_prices(json.load(response)["data"])
    finally:
        conn.close()
    if not prices:
        raise SystemExit("Magpie 未返回有效单价，保留原快照")
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps([p.model_dump() for p in prices.values()]), encoding="utf-8")
    temp.replace(path)
    print(f"已同步 {len(prices)} 个模型到 {path}")
