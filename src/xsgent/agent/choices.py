"""用户决策偏好记录与跨会话审计（五视角正交抉择 + 本地 JSONL 持久化）。"""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent.config import xsgent_home
from xsgent.logs import get_logger

_log = get_logger(__name__)

MAX_VALID_DECISION_MS = 120_000

DIRECTION_ORDER: tuple[str, ...] = ("execute", "deepen", "verify", "pivot", "expand")


@dataclass(frozen=True, slots=True)
class DirectionSpec:
    key: str
    label: str
    icon: str
    tagline: str
    prompt_hint: str


DIRECTIONS: dict[str, DirectionSpec] = {
    "execute": DirectionSpec(
        key="execute",
        label="落地",
        icon="⚡",
        tagline="先跑起来见真章",
        prompt_hint="Implement, run, ship, or apply concrete changes right away.",
    ),
    "deepen": DirectionSpec(
        key="deepen",
        label="深挖",
        icon="🧭",
        tagline="把底层权衡聊透",
        prompt_hint="Analyze architecture, root causes, edge cases, or design trade-offs.",
    ),
    "verify": DirectionSpec(
        key="verify",
        label="加固",
        icon="🛡",
        tagline="把边界和安全织密",
        prompt_hint="Test, benchmark, audit security/regressions, or verify invariants.",
    ),
    "pivot": DirectionSpec(
        key="pivot",
        label="换路",
        icon="🌀",
        tagline="跳出框架另辟蹊径",
        prompt_hint="Challenge current assumptions or propose a simpler/alternative approach.",
    ),
    "expand": DirectionSpec(
        key="expand",
        label="延展",
        icon="✨",
        tagline="顺势长出新体验",
        prompt_hint="Extend with a new capability, UX upgrade, or adjacent integration.",
    ),
    "custom": DirectionSpec(
        key="custom",
        label="自主",
        icon="★",
        tagline="走出预设之外的新路线",
        prompt_hint="User-authored custom direction outside offered suggestions.",
    ),
}

_DIRECTION_ALIASES: dict[str, str] = {
    "execute": "execute",
    "落地": "execute",
    "执行": "execute",
    "推进": "execute",
    "deepen": "deepen",
    "深挖": "deepen",
    "深入": "deepen",
    "架构": "deepen",
    "verify": "verify",
    "加固": "verify",
    "验证": "verify",
    "测试": "verify",
    "pivot": "pivot",
    "换路": "pivot",
    "重构": "pivot",
    "另辟蹊径": "pivot",
    "expand": "expand",
    "延展": "expand",
    "拓展": "expand",
    "扩展": "expand",
    "custom": "custom",
    "自主": "custom",
    "自定义": "custom",
}

_PERSONA_LABELS: dict[str, str] = {
    "execute": "务实推进派",
    "deepen": "架构深挖派",
    "verify": "稳健守门派",
    "pivot": "跳出框架派",
    "expand": "体验共创派",
}


def normalize_direction(raw: str | None, *, default: str = "execute") -> str:
    if not raw:
        return default
    cleaned = raw.strip().lower().strip("[]【】()（）:：- ")
    return _DIRECTION_ALIASES.get(cleaned, default)


def direction_label(direction: str) -> str:
    spec = DIRECTIONS.get(direction) or DIRECTIONS["custom"]
    return spec.label


@dataclass(frozen=True, slots=True)
class SuggestionItem:
    text: str
    direction: str
    label: str

    def to_dict(self) -> dict[str, str]:
        spec = DIRECTIONS.get(self.direction) or DIRECTIONS["execute"]
        return {
            "text": self.text,
            "direction": spec.key,
            "label": self.label or spec.label,
        }


def choice_history_path() -> Path:
    return xsgent_home() / "choice-history.jsonl"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
    except OSError as exc:
        _log.warning("写入选择历史失败 path=%s err=%s", path, exc)


def record_user_choice(
    session: Any,
    *,
    source: str,
    options: list[dict[str, Any]],
    selected_text: str,
    selected_index: int | None,
    direction: str,
    outcome: str,
    latency_ms: int | None = None,
    active_dwell_ms: int | None = None,
    followed_recommended: bool | None = None,
    similarity: float | None = None,
    closest_direction: str | None = None,
    ignore_reason: str | None = None,
    history_path: Path | None = None,
) -> dict[str, Any]:
    """同时写入当前会话 JSONL（供 SessionTree 展示）和全局 choice-history.jsonl（供用户审计）。"""
    norm_dir = normalize_direction(direction, default="custom")
    spec = DIRECTIONS.get(norm_dir) or DIRECTIONS["custom"]
    clean_options: list[dict[str, Any]] = []
    for item in options:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        opt_dir = normalize_direction(str(item.get("direction") or ""), default="execute")
        opt_label = str(item.get("label") or direction_label(opt_dir)).strip()
        entry: dict[str, Any] = {
            "text": text,
            "direction": opt_dir,
            "label": opt_label,
        }
        if item.get("recommended") is True:
            entry["recommended"] = True
        clean_options.append(entry)

    record: dict[str, Any] = {
        "type": "user/choice",
        "at": _now_iso(),
        "session_id": getattr(session, "id", ""),
        "session_title": getattr(session, "title", "") or "",
        "source": source,
        "outcome": outcome,
        "direction": spec.key,
        "direction_label": spec.label,
        "selected_index": selected_index,
        "selected_text": selected_text.strip(),
        "options": clean_options,
    }
    if latency_ms is not None and latency_ms >= 0:
        record["latency_ms"] = int(latency_ms)
    if active_dwell_ms is not None and active_dwell_ms >= 0:
        record["active_dwell_ms"] = int(active_dwell_ms)
    if followed_recommended is not None:
        record["followed_recommended"] = bool(followed_recommended)
    if similarity is not None:
        record["similarity"] = round(float(similarity), 4)
    if closest_direction:
        record["closest_direction"] = str(closest_direction)
    if ignore_reason:
        record["ignore_reason"] = str(ignore_reason)

    append_audit = getattr(session, "append_audit_event", None)
    if callable(append_audit):
        try:
            append_audit(record)
        except Exception as exc:
            _log.warning("写入会话 choice 事件失败 err=%s", exc)

    _append_jsonl(history_path or choice_history_path(), record)
    return record


def load_choice_history(
    *,
    days: float | None = None,
    session_id: str | None = None,
    history_path: Path | None = None,
) -> list[dict[str, Any]]:
    """读取本地 choice-history.jsonl，按时间倒序返回（可选按最近 N 天过滤）。"""
    path = history_path or choice_history_path()
    if not path.is_file():
        return []
    cutoff: datetime | None = None
    if days is not None and days > 0:
        cutoff = datetime.now(UTC) - timedelta(days=days)

    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "user/choice":
                    continue
                if session_id and str(obj.get("session_id") or "") != session_id:
                    continue
                if cutoff is not None:
                    dt = _parse_iso(obj.get("at"))
                    if dt is not None and dt < cutoff:
                        continue
                records.append(obj)
    except OSError as exc:
        _log.warning("读取选择历史失败 path=%s err=%s", path, exc)
        return []

    records.reverse()
    return records


def _median_ms(values: list[int]) -> int | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 == 1 else round((s[mid - 1] + s[mid]) / 2)


def build_user_choice_audit(
    *,
    days: float | None = None,
    session_id: str | None = None,
    history_path: Path | None = None,
    recent_limit: int = 50,
) -> dict[str, Any]:
    """汇总用户指纹审计指标（支持跨会话时间窗或单会话作用域）。"""
    records = load_choice_history(days=days, session_id=session_id, history_path=history_path)
    total = len(records)

    buckets: dict[str, list[dict[str, Any]]] = {k: [] for k in (*DIRECTION_ORDER, "custom")}
    latencies: list[int] = []
    picked_count = 0
    extended_count = 0
    rewritten_count = 0
    custom_count = 0
    ignored_count = 0
    stale_latency_count = 0

    for rec in records:
        d = normalize_direction(str(rec.get("direction") or ""), default="custom")
        if d not in buckets:
            d = "custom"
        buckets[d].append(rec)
        outcome = str(rec.get("outcome") or "")
        if outcome == "picked":
            picked_count += 1
        elif outcome == "extended":
            extended_count += 1
        elif outcome == "rewritten":
            rewritten_count += 1
        elif outcome == "ignored":
            ignored_count += 1
        elif outcome == "custom" or d == "custom":
            custom_count += 1
        raw_dwell = rec.get("active_dwell_ms")
        raw_lat = rec.get("latency_ms")
        eff_lat = (
            int(raw_dwell)
            if isinstance(raw_dwell, (int, float)) and raw_dwell >= 0
            else (int(raw_lat) if isinstance(raw_lat, (int, float)) and raw_lat >= 0 else None)
        )
        if eff_lat is not None:
            if eff_lat <= MAX_VALID_DECISION_MS:
                latencies.append(eff_lat)
            else:
                stale_latency_count += 1

    dir_rows: list[dict[str, Any]] = []
    for key in (*DIRECTION_ORDER, "custom"):
        spec = DIRECTIONS[key]
        items = buckets[key]
        cnt = len(items)
        share = round((cnt / total) * 100, 1) if total else 0.0
        dir_lats = []
        for r in items:
            rd = r.get("active_dwell_ms")
            rl = r.get("latency_ms")
            el = (
                int(rd)
                if isinstance(rd, (int, float)) and rd >= 0
                else (int(rl) if isinstance(rl, (int, float)) and rl >= 0 else None)
            )
            if el is not None and el <= MAX_VALID_DECISION_MS:
                dir_lats.append(el)
        avg_lat = round(sum(dir_lats) / len(dir_lats)) if dir_lats else None
        if cnt == 0:
            tag = "未触发"
        elif share >= 30.0:
            tag = "核心偏好"
        elif share >= 15.0:
            tag = "稳定倾向"
        else:
            tag = "偶尔采用"
        dir_rows.append(
            {
                "key": spec.key,
                "label": spec.label,
                "icon": spec.icon,
                "tagline": spec.tagline,
                "count": cnt,
                "share": share,
                "avg_latency_ms": avg_lat,
                "tag": tag,
            }
        )

    five_rows = [row for row in dir_rows if row["key"] in DIRECTION_ORDER]
    five_sorted = sorted(five_rows, key=lambda r: r["count"], reverse=True)
    top_dir = five_sorted[0] if five_sorted and five_sorted[0]["count"] > 0 else None

    if total == 0:
        persona = "待观察"
    elif (custom_count / total) >= 0.45:
        persona = "独立破局型"
    elif top_dir is None:
        persona = "自主探索型"
    else:
        persona = _PERSONA_LABELS.get(str(top_dir["key"]), "多元平衡派")

    recent: list[dict[str, Any]] = []
    for rec in records[: max(1, recent_limit)]:
        raw_options = rec.get("options")
        opts: list[Any] = raw_options if isinstance(raw_options, list) else []
        sel_idx = rec.get("selected_index")
        skipped: list[str] = []
        for idx, opt in enumerate(opts):
            if not isinstance(opt, dict):
                continue
            if isinstance(sel_idx, int) and idx == sel_idx:
                continue
            lbl = str(opt.get("label") or direction_label(str(opt.get("direction") or "")))
            if lbl and lbl not in skipped:
                skipped.append(lbl)
        recent.append(
            {
                "at": rec.get("at") or "",
                "session_id": rec.get("session_id") or "",
                "session_title": rec.get("session_title") or "",
                "source": rec.get("source") or "suggest",
                "outcome": rec.get("outcome") or "picked",
                "direction": normalize_direction(str(rec.get("direction") or ""), default="custom"),
                "direction_label": str(
                    rec.get("direction_label")
                    or direction_label(str(rec.get("direction") or "custom"))
                ),
                "selected_text": str(rec.get("selected_text") or ""),
                "selected_index": sel_idx if isinstance(sel_idx, int) else None,
                "options": opts,
                "skipped_labels": skipped,
                "latency_ms": rec.get("latency_ms")
                if isinstance(rec.get("latency_ms"), (int, float))
                else None,
            }
        )

    return {
        "days": days,
        "total": total,
        "session_id": session_id or None,
        "picked_count": picked_count,
        "extended_count": extended_count,
        "rewritten_count": rewritten_count,
        "custom_count": custom_count,
        "ignored_count": ignored_count,
        "custom_rate": round((custom_count / total) * 100, 1) if total else 0.0,
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
        "median_latency_ms": _median_ms(latencies),
        "stale_latency_count": stale_latency_count,
        "persona": persona,
        "top_direction": top_dir,
        "directions": dir_rows,
        "recent": recent,
        "generated_at": int(time.time()),
    }
