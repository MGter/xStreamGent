"""分支展示名与执行模型。控制接口和日志继续使用原来的标识。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

_GENERATED = re.compile(r"(?:subagent|branch|agent)[-_]?\d+|[a-f0-9-]{24,}|\d{8}-\d{6}-\w+", re.I)
_REVIEW = re.compile(r"验收 (\S+) \(r(\d+)\)")
_ROLES = {"explorer": "调研代理", "verifier": "验收代理", "coder": "开发代理"}


class BranchNames:
    """按派发顺序消歧。短名不变，重复任务的后续实例增加序号。"""

    def __init__(self) -> None:
        self._by_branch: dict[str, str] = {}
        self._counts: Counter[str] = Counter()

    def add(self, child_id: str, row: Mapping[str, Any]) -> str:
        role = str(row.get("role") or "")
        description = " ".join(str(row.get("description") or "").split())
        branch = str(row.get("branch_id") or row.get("label") or child_id)
        review = _REVIEW.fullmatch(description) if role == "verifier" else None
        if review:
            task = self._by_branch.get(review[1], review[1])
            description = f"验收「{task}」· 第 {review[2]} 轮"
        name = next(
            (
                text
                for text in (description, branch)
                if text
                and text not in {"执行任务", "子任务", "subagent", child_id}
                and not _GENERATED.fullmatch(text)
            ),
            "",
        )
        fallback = not name
        name = name or _ROLES.get(role, "子任务")
        self._counts[name] += 1
        if fallback or self._counts[name] > 1:
            name = f"{name} · {self._counts[name]}"
        self._by_branch[branch] = name
        return name


def branch_names(rows: Mapping[str, dict[str, Any]]) -> dict[str, str]:
    names = BranchNames()
    return {key: names.add(key, row) for key, row in rows.items() if isinstance(row, dict)}


def model_label(row: Mapping[str, Any]) -> str:
    """区分排队配置、模型路由和本轮执行模型，历史缺失时不猜测。"""
    model = str(row.get("model") or "").strip()
    if row.get("status") in ("queued", "starting"):
        return f"计划模型 · {model}" if model else "执行模型 · 待分配"
    actual = str(row.get("response_model") or "").strip()
    if actual and actual != model and not actual.startswith(("group/", "auto/")):
        if model and model.rsplit("/", 1)[-1] == actual:
            return f"执行模型 · {model}"
        requested = f"（请求 · {model}）" if model else ""
        return f"执行模型 · {actual}{requested}"
    if not model:
        return "执行模型 · 未记录"
    if model.startswith(("group/", "auto/")):
        return f"模型路由 · {model}（实际模型未返回）"
    return f"执行模型 · {model}"
