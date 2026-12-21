"""定时把指标汇总写进日志。"""

from __future__ import annotations

import logging

from app.metrics import summarize

log = logging.getLogger("app.server")


def flush(report: dict[str, list[float]]) -> None:
    for name, values in summarize(report).items():
        log.info("%s avg=%.2f p95=%.2f", name, values["avg"], values["p95"])
