"""本机用量概览聚合（L3 应用服务层）：汇总根会话 Token、热力图、书籍等价换算、模型与项目排行。

仅供上层前端（Web / TUI / CLI）调用；严禁导入 L4 或跨模块私有符号。
统计时跳过带 ``parent_id`` 的子会话文件，改从根会话的 ``subagent/completed`` 事件累计子代理用量，
避免与子会话 JSONL 重复计算。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from xsgent.agent.cost import calculate_cost, format_cost
from xsgent.agent.session import SESSION_ID_PATTERN, SessionStore, is_temp_workspace
from xsgent.agent.storage import FileFingerprint, LocalSessionLog, StorageError
from xsgent.config import Settings, find_model_price, model_display, xsgent_home
from xsgent.llm import TokenUsage
from xsgent.remote.target import RemoteTarget

_CACHE_VERSION = 3
USAGE_SUMMARY_KEY = "usage_overview"
_USAGE_SUMMARY_VERSION = 1
_CACHE_LOCK = threading.RLock()
_MEM_CACHE_MAX_PATHS = 64
_MEM_CACHE: OrderedDict[Path, dict[str, dict[str, Any]]] = OrderedDict()
_LOADED_PATHS: set[Path] = set()

UNKNOWN_MODEL = "未知模型"
HEATMAP_WEEKS = 26

# 8 级世界级经典著作量级阶梯：(等级, 称号, 书名, 作者/出处, 单位, 单本基准 tokens, 门槛 tokens)
_BOOK_TIERS: tuple[tuple[int, str, str, str, str, int, int], ...] = (
    (1, "短篇初逢", "《麦琪的礼物》", "欧·亨利", "篇", 2_500, 2_500),
    (2, "星际童话", "《小王子》", "圣埃克苏佩里", "本", 25_000, 30_000),
    (3, "魔幻长卷", "《百年孤独》", "马尔克斯", "本", 180_000, 200_000),
    (4, "全集殿堂", "《莎士比亚全集》", "莎士比亚", "套", 1_200_000, 1_500_000),
    (5, "文学长河", "《人间喜剧》全集", "巴尔扎克", "套", 10_000_000, 15_000_000),
    (6, "百科典藏", "《大英百科全书》", "32 卷全本", "套", 60_000_000, 150_000_000),
    (7, "文明总汇", "《四库全书》", "清代大型丛书", "套", 1_200_000_000, 1_500_000_000),
    (8, "世界书海", "《古腾堡世界书库》", "约 7 万册公版经典", "座", 6_000_000_000, 15_000_000_000),
)

_AT_RE = re.compile(rb'"at"\s*:\s*"([^"]+)"')
_ROLE_RE = re.compile(rb'"role"\s*:\s*"(user|assistant|tool|system)"')
_FAST_DATE_ONLY_PREFIXES = (
    b'{"type": "tool/executed"',
    b'{"type":"tool/executed"',
    b'{"type": "context/snapshot"',
    b'{"type":"context/snapshot"',
    b'{"type": "turn/started"',
    b'{"type":"turn/started"',
    b'{"type": "turn/completed"',
    b'{"type":"turn/completed"',
    b'{"type": "bg_job/',
    b'{"type":"bg_job/',
)


@lru_cache(maxsize=512)
def _resolve_local_dir(cwd: str) -> str:
    try:
        return str(Path(cwd).resolve())
    except OSError:
        return cwd


def _workspace_key(cwd: str, remote: str | None) -> str:
    if remote is not None:
        return f"{remote}{cwd}"
    return _resolve_local_dir(cwd)


def _short_project_name(place: str) -> str:
    cleaned = place.rstrip("/\\")
    if not cleaned:
        return place or "未知项目"
    parts = re.split(r"[/\\]", cleaned)
    return parts[-1] or cleaned


def _remote_dest(remote: str | None) -> str | None:
    if not remote:
        return None
    try:
        return RemoteTarget.parse(remote).destination
    except ValueError:
        return remote.removeprefix("ssh://")


def _split_workspace_key(workspace_key: str) -> tuple[str | None, str]:
    """把 workspace_key 拆分为 (remote_dest, path)；用于当前工作区无历史记录时的下拉项展示。"""
    if workspace_key.startswith("ssh://"):
        rest = workspace_key[len("ssh://") :]
        slash = rest.find("/")
        if slash > 0:
            raw_remote = f"ssh://{rest[:slash]}"
            return _remote_dest(raw_remote), rest[slash:]
    return None, workspace_key


def _format_book_count(count: float) -> str:
    if count <= 0:
        return "0"
    if count < 0.05:
        return "<0.1"
    if count < 10:
        text = f"{count:.1f}"
        return text[:-2] if text.endswith(".0") else text
    return f"{round(count):,}"


def book_equivalence(total_tokens: int) -> dict[str, Any]:
    """按 Token 总量换算对应的世界级经典著作等级（Lv.1–Lv.8，0 表示尚未产生用量）。"""
    total = max(0, int(total_tokens))
    tiers_payload: list[dict[str, Any]] = []
    for idx, (lvl, name, title, author, unit, unit_tokens, threshold) in enumerate(_BOOK_TIERS):
        next_threshold = _BOOK_TIERS[idx + 1][6] if idx + 1 < len(_BOOK_TIERS) else None
        tiers_payload.append(
            {
                "level": lvl,
                "tierName": name,
                "title": title,
                "author": author,
                "unit": unit,
                "unitTokens": unit_tokens,
                "threshold": threshold,
                "maxTokens": next_threshold,
            }
        )

    (
        first_lvl,
        first_name,
        first_title,
        first_author,
        first_unit,
        first_unit_tokens,
        first_threshold,
    ) = _BOOK_TIERS[0]
    if total < first_threshold:
        count = total / first_unit_tokens if total > 0 else 0.0
        formatted = _format_book_count(count)
        summary = (
            "扉页尚白，现在开始书写你的第一篇章。"
            if total <= 0
            else f"你的 Token 用量相当于 {formatted} {first_unit}{first_title}。"
        )
        progress = max(0.0, min(1.0, total / max(1, first_threshold)))
        return {
            "level": 0,
            "tierName": "未启程",
            "title": first_title,
            "author": first_author,
            "unit": first_unit,
            "unitTokens": first_unit_tokens,
            "count": round(count, 4),
            "formattedCount": formatted,
            "summary": summary,
            "nextTier": {
                "level": first_lvl,
                "tierName": first_name,
                "title": first_title,
                "author": first_author,
                "threshold": first_threshold,
                "remainingTokens": max(0, first_threshold - total),
                "progress": round(progress, 4),
            },
            "tiers": tiers_payload,
        }

    chosen_idx = 0
    for idx, tier in enumerate(_BOOK_TIERS):
        if total >= tier[6]:
            chosen_idx = idx
    lvl, tier_name, title, author, unit, unit_tokens, threshold = _BOOK_TIERS[chosen_idx]
    count = total / unit_tokens
    formatted = _format_book_count(count)
    summary = f"你的 Token 用量相当于 {formatted} {unit}{title}。"

    next_tier: dict[str, Any] | None = None
    if chosen_idx + 1 < len(_BOOK_TIERS):
        n_lvl, n_name, n_title, n_author, _, _, n_threshold = _BOOK_TIERS[chosen_idx + 1]
        span = max(1, n_threshold - threshold)
        progress = max(0.0, min(1.0, (total - threshold) / span))
        next_tier = {
            "level": n_lvl,
            "tierName": n_name,
            "title": n_title,
            "author": n_author,
            "threshold": n_threshold,
            "remainingTokens": max(0, n_threshold - total),
            "progress": round(progress, 4),
        }

    return {
        "level": lvl,
        "tierName": tier_name,
        "title": title,
        "author": author,
        "unit": unit,
        "unitTokens": unit_tokens,
        "count": round(count, 4),
        "formattedCount": formatted,
        "summary": summary,
        "nextTier": next_tier,
        "tiers": tiers_payload,
    }


def _parse_local_date(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.date().isoformat()


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _cache_path(directory: Path) -> Path:
    digest = hashlib.sha256(os.fsencode(str(directory))).hexdigest()[:16]
    return xsgent_home() / "cache" / f"usage-overview-{digest}.json"


def _load_cache(path: Path) -> dict[str, dict[str, Any]]:
    with _CACHE_LOCK:
        if path in _MEM_CACHE and path in _LOADED_PATHS:
            _MEM_CACHE.move_to_end(path)
            return _MEM_CACHE[path]
        entries: dict[str, dict[str, Any]] = {}
        try:
            payload = json.loads(path.read_bytes())
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("v") == _CACHE_VERSION:
            raw_entries = payload.get("entries")
            if isinstance(raw_entries, dict):
                for sid, item in raw_entries.items():
                    if isinstance(sid, str) and isinstance(item, dict):
                        entries[sid] = item
        _MEM_CACHE[path] = entries
        _LOADED_PATHS.add(path)
        _MEM_CACHE.move_to_end(path)
        while len(_MEM_CACHE) > _MEM_CACHE_MAX_PATHS:
            evicted, _ = _MEM_CACHE.popitem(last=False)
            _LOADED_PATHS.discard(evicted)
        return entries


def _save_cache(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    data = json.dumps(
        {"v": _CACHE_VERSION, "entries": entries},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass


def _add_day_bucket(
    days: dict[str, list[int]],
    day: str,
    *,
    main_tok: int = 0,
    sub_tok: int = 0,
    prompt_tok: int = 0,
    cached_tok: int = 0,
    msg_cnt: int = 0,
    req_cnt: int = 0,
    main_prompt: int = 0,
    main_cached: int = 0,
    sub_prompt: int = 0,
    sub_cached: int = 0,
) -> None:
    bucket = days.get(day)
    if bucket is None:
        bucket = [0] * 10
        days[day] = bucket
    bucket[0] += main_tok
    bucket[1] += sub_tok
    bucket[2] += prompt_tok
    bucket[3] += cached_tok
    bucket[4] += msg_cnt
    bucket[5] += req_cnt
    bucket[6] += main_prompt
    bucket[7] += main_cached
    bucket[8] += sub_prompt
    bucket[9] += sub_cached


def _add_day_model_bucket(
    day_models: dict[str, dict[str, list[int]]],
    day: str,
    model: str,
    *,
    total_tok: int = 0,
    prompt_tok: int = 0,
    cached_tok: int = 0,
    completion_tok: int = 0,
    req_cnt: int = 0,
    write_tok: int = 0,
    write_5m: int = 0,
    write_1h: int = 0,
    write_covered: int = 0,
) -> None:
    models = day_models.get(day)
    if models is None:
        models = {}
        day_models[day] = models
    bucket = models.get(model)
    if bucket is None:
        bucket = [0] * 9
        models[model] = bucket
    bucket[0] += total_tok
    bucket[1] += prompt_tok
    bucket[2] += cached_tok
    bucket[3] += completion_tok
    bucket[4] += req_cnt
    bucket[5] += write_tok
    bucket[6] += write_5m
    bucket[7] += write_1h
    bucket[8] += write_covered


def _prune_zero_buckets(
    days: dict[str, list[int]], day_models: dict[str, dict[str, list[int]]]
) -> None:
    for day in [k for k, v in days.items() if not any(v)]:
        del days[day]
    for day in list(day_models):
        models = day_models[day]
        for model in [m for m, v in models.items() if not any(v)]:
            del models[model]
        if not models:
            del day_models[day]


def _fingerprint_base(fp: FileFingerprint) -> dict[str, Any]:
    """构造用量缓存条目的指纹字段（失效占位条目也用它）。"""
    return {
        "m": fp.mtime_ns,
        "s": fp.size,
        "i": fp.ino,
        "mm": fp.manifest_mtime_ns,
        "msz": fp.manifest_size,
        "mio": fp.manifest_ino,
        "v": False,
        "ch": False,
    }


def _restore_usage_state(data: Any, fallback_date: str) -> dict[str, Any] | None:
    """校验并恢复清单里保存的用量扫描状态；非法返回 None 以回退全量扫描。"""
    if not isinstance(data, dict) or not data.get("meta_loaded"):
        return None
    try:
        raw_days = data.get("days")
        raw_dm = data.get("dm")
        if not isinstance(raw_days, dict) or not isinstance(raw_dm, dict):
            return None
        days = {str(k): [int(x) for x in v] for k, v in raw_days.items() if isinstance(v, list)}
        day_models: dict[str, dict[str, list[int]]] = {}
        for day, models in raw_dm.items():
            if not isinstance(day, str) or not isinstance(models, dict):
                continue
            parsed_models: dict[str, list[int]] = {}
            for model, bucket in models.items():
                if isinstance(model, str) and isinstance(bucket, list):
                    if len(bucket) != 9:
                        return None
                    parsed_models[model] = [int(x) for x in bucket]
            day_models[day] = parsed_models
        pending_raw = data.get("pending")
        pending_usage: (
            tuple[str, str, bool, bool, int, int, int, int, int, int, int, int] | None
        ) = None
        if isinstance(pending_raw, list) and len(pending_raw) != 12:
            return None
        if isinstance(pending_raw, list) and len(pending_raw) == 12:
            pending_usage = (
                str(pending_raw[0]),
                str(pending_raw[1]),
                bool(pending_raw[2]),
                bool(pending_raw[3]),
                int(pending_raw[4]),
                int(pending_raw[5]),
                int(pending_raw[6]),
                int(pending_raw[7]),
                int(pending_raw[8]),
                int(pending_raw[9]),
                int(pending_raw[10]),
                int(pending_raw[11]),
            )
        raw_cwd = data.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd:
            return None
        raw_remote = data.get("rm")
        if raw_remote is not None and not isinstance(raw_remote, str):
            return None
        raw_cur_model = data.get("cur_model")
        raw_recent = data.get("recent_call_model")
        return {
            "days": days,
            "day_models": day_models,
            "cwd": raw_cwd,
            "remote": raw_remote,
            "created_date": str(data.get("cd") or fallback_date),
            "archived": bool(data.get("ar", False)),
            "cur_date": str(data.get("cur_date") or fallback_date),
            "cur_model": raw_cur_model if isinstance(raw_cur_model, str) else None,
            "recent_call_model": raw_recent if isinstance(raw_recent, str) else None,
            "total_messages": int(data.get("mc", 0)),
            "total_tokens": int(data.get("tt", 0)),
            "pending_usage": pending_usage,
        }
    except (TypeError, ValueError):
        return None


def _scan_usage_core(
    log: LocalSessionLog,
    sid: str,
    fp: FileFingerprint,
    base: dict[str, Any],
    fallback_date: str,
    *,
    resume: dict[str, Any] | None,
    start_offset: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int]:
    """扫描逻辑流并返回 (缓存条目, 摘要状态, covered_bytes)；resume 失效时条目为 None。"""

    def fail() -> tuple[dict[str, Any] | None, dict[str, Any] | None, int]:
        if resume is not None:
            return None, None, 0
        return base, None, 0

    days: dict[str, list[int]] = {}
    day_models: dict[str, dict[str, list[int]]] = {}
    cwd = ""
    remote: str | None = None
    created_date = fallback_date
    archived = False
    cur_date = fallback_date
    cur_model: str | None = None
    recent_call_model: str | None = None
    total_messages = 0
    total_tokens = 0
    # 紧跟在 usage 之后的 llm/call(ok) 可回填缺失的 model / at
    pending_usage: tuple[str, str, bool, bool, int, int, int, int, int, int, int, int] | None = None
    meta_loaded = False

    if resume is not None:
        restored = _restore_usage_state(resume, fallback_date)
        if restored is None:
            return None, None, 0
        days = restored["days"]
        day_models = restored["day_models"]
        cwd = restored["cwd"]
        remote = restored["remote"]
        created_date = restored["created_date"]
        archived = restored["archived"]
        cur_date = restored["cur_date"]
        cur_model = restored["cur_model"]
        recent_call_model = restored["recent_call_model"]
        total_messages = restored["total_messages"]
        total_tokens = restored["total_tokens"]
        pending_usage = restored["pending_usage"]
        meta_loaded = True

    covered = start_offset
    try:
        for raw_line in log.iter_lines_from(sid, start_offset):
            covered += len(raw_line) + 1
            line = raw_line.strip()
            if not line:
                continue
            if not meta_loaded:
                try:
                    meta = json.loads(line)
                except ValueError:
                    return fail()
                if not isinstance(meta, dict) or meta.get("type") != "meta":
                    return fail()
                if meta.get("parent_id") is not None:
                    base["v"] = True
                    base["ch"] = True
                    return base, None, 0
                raw_cwd = meta.get("cwd")
                if not isinstance(raw_cwd, str) or not raw_cwd:
                    return fail()
                raw_remote = meta.get("remote")
                if raw_remote is not None and not isinstance(raw_remote, str):
                    return fail()
                cwd = raw_cwd
                remote = raw_remote
                parsed_created = _parse_local_date(meta.get("created_at"))
                created_date = parsed_created or fallback_date
                cur_date = created_date
                meta_loaded = True
                continue

            # 高频大体积遥测行：只快速提取时间戳，避免完整 json.loads
            if line.startswith(_FAST_DATE_ONLY_PREFIXES):
                m_at = _AT_RE.search(line)
                if m_at:
                    parsed = _parse_local_date(m_at.group(1).decode("utf-8", "ignore"))
                    if parsed:
                        cur_date = parsed
                continue

            # 消息行可能含大图 base64：大行用正则提取角色与时间
            if line.startswith((b'{"type": "message"', b'{"type":"message"')):
                pending_usage = None
                recent_call_model = None
                if len(line) > 131_072:
                    m_at = _AT_RE.search(line[:512]) or _AT_RE.search(line[-512:])
                    if m_at:
                        parsed = _parse_local_date(m_at.group(1).decode("utf-8", "ignore"))
                        if parsed:
                            cur_date = parsed
                    m_role = _ROLE_RE.search(line[:1024])
                    if m_role and m_role.group(1) in (b"user", b"assistant"):
                        total_messages += 1
                        _add_day_bucket(days, cur_date, msg_cnt=1)
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                parsed = _parse_local_date(event.get("at"))
                if parsed:
                    cur_date = parsed
                msg = event.get("message")
                if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                    total_messages += 1
                    _add_day_bucket(days, cur_date, msg_cnt=1)
                continue

            if not (
                b'"usage"' in line
                or b'"llm/call"' in line
                or b'"session/model"' in line
                or b'"session/archive"' in line
                or b'"subagent/completed"' in line
            ):
                m_at = _AT_RE.search(line)
                if m_at:
                    parsed = _parse_local_date(m_at.group(1).decode("utf-8", "ignore"))
                    if parsed:
                        cur_date = parsed
                continue

            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue

            kind = event.get("type")
            ev_date = _parse_local_date(event.get("at"))
            if ev_date:
                cur_date = ev_date

            if kind == "session/model":
                pending_usage = None
                recent_call_model = None
                raw_model = event.get("model")
                cur_model = (
                    raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
                )
            elif kind == "session/archive":
                pending_usage = None
                archived = bool(event.get("archived", True))
            elif kind == "usage":
                p_tok = _safe_nonneg_int(event.get("prompt_tokens"))
                c_tok = _safe_nonneg_int(event.get("completion_tokens"))
                t_tok = _safe_nonneg_int(event.get("total_tokens"))
                ca_tok = min(_safe_nonneg_int(event.get("cached_tokens")), p_tok)
                w_tok = _safe_nonneg_int(event.get("cache_write_tokens"))
                w5 = _safe_nonneg_int(event.get("cache_write_5m_tokens"))
                w1 = _safe_nonneg_int(event.get("cache_write_1h_tokens"))
                w_cov = min(
                    p_tok,
                    _safe_nonneg_int(
                        event.get(
                            "cache_write_observed_prompt_tokens",
                            p_tok if type(event.get("cache_write_tokens")) is int else 0,
                        )
                    ),
                )

                if t_tok == 0 and (p_tok > 0 or c_tok > 0):
                    t_tok = p_tok + c_tok
                raw_model = event.get("model")
                explicit_model = (
                    raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
                )
                u_date = ev_date or cur_date
                u_model = explicit_model or recent_call_model or cur_model or UNKNOWN_MODEL
                has_call_model = explicit_model is not None or recent_call_model is not None
                recent_call_model = None
                if t_tok > 0 or p_tok > 0 or c_tok > 0:
                    total_tokens += t_tok
                    _add_day_bucket(
                        days,
                        u_date,
                        main_tok=t_tok,
                        prompt_tok=p_tok,
                        cached_tok=ca_tok,
                        req_cnt=1,
                        main_prompt=p_tok,
                        main_cached=ca_tok,
                    )
                    _add_day_model_bucket(
                        day_models,
                        u_date,
                        u_model,
                        total_tok=t_tok,
                        prompt_tok=p_tok,
                        cached_tok=ca_tok,
                        completion_tok=c_tok,
                        req_cnt=1,
                        write_tok=w_tok,
                        write_5m=w5,
                        write_1h=w1,
                        write_covered=w_cov,
                    )
                    pending_usage = (
                        u_date,
                        u_model,
                        ev_date is None,
                        not has_call_model,
                        t_tok,
                        p_tok,
                        ca_tok,
                        c_tok,
                        w_tok,
                        w5,
                        w1,
                        w_cov,
                    )
                else:
                    pending_usage = None
            elif kind == "llm/call":
                call_model = event.get("model")
                cleaned_model = (
                    call_model.strip()
                    if isinstance(call_model, str) and call_model.strip()
                    else None
                )
                if pending_usage is not None and event.get("status") == "ok":
                    (
                        old_date,
                        old_model,
                        missing_date,
                        missing_model,
                        t_tok,
                        p_tok,
                        ca_tok,
                        c_tok,
                        w_tok,
                        w5,
                        w1,
                        w_cov,
                    ) = pending_usage
                    new_date = ev_date if (missing_date and ev_date is not None) else old_date
                    new_model = cleaned_model if (missing_model and cleaned_model) else old_model
                    if new_date != old_date:
                        _add_day_bucket(
                            days,
                            old_date,
                            main_tok=-t_tok,
                            prompt_tok=-p_tok,
                            cached_tok=-ca_tok,
                            req_cnt=-1,
                            main_prompt=-p_tok,
                            main_cached=-ca_tok,
                        )
                        _add_day_bucket(
                            days,
                            new_date,
                            main_tok=t_tok,
                            prompt_tok=p_tok,
                            cached_tok=ca_tok,
                            req_cnt=1,
                            main_prompt=p_tok,
                            main_cached=ca_tok,
                        )
                    if new_date != old_date or new_model != old_model:
                        _add_day_model_bucket(
                            day_models,
                            old_date,
                            old_model,
                            total_tok=-t_tok,
                            prompt_tok=-p_tok,
                            cached_tok=-ca_tok,
                            completion_tok=-c_tok,
                            req_cnt=-1,
                            write_tok=-w_tok,
                            write_5m=-w5,
                            write_1h=-w1,
                            write_covered=-w_cov,
                        )
                        _add_day_model_bucket(
                            day_models,
                            new_date,
                            new_model,
                            total_tok=t_tok,
                            prompt_tok=p_tok,
                            cached_tok=ca_tok,
                            completion_tok=c_tok,
                            req_cnt=1,
                            write_tok=w_tok,
                            write_5m=w5,
                            write_1h=w1,
                            write_covered=w_cov,
                        )
                elif event.get("status") == "ok" and cleaned_model:
                    recent_call_model = cleaned_model
                pending_usage = None
            elif kind == "subagent/completed":
                pending_usage = None
                raw_usage = event.get("usage")
                if not isinstance(raw_usage, dict):
                    continue
                p_tok = _safe_nonneg_int(raw_usage.get("prompt_tokens"))
                c_tok = _safe_nonneg_int(raw_usage.get("completion_tokens"))
                t_tok = _safe_nonneg_int(raw_usage.get("total_tokens"))
                ca_tok = min(_safe_nonneg_int(raw_usage.get("cached_tokens")), p_tok)
                w_tok = _safe_nonneg_int(raw_usage.get("cache_write_tokens"))
                w5 = _safe_nonneg_int(raw_usage.get("cache_write_5m_tokens"))
                w1 = _safe_nonneg_int(raw_usage.get("cache_write_1h_tokens"))
                w_cov = min(
                    p_tok,
                    _safe_nonneg_int(
                        raw_usage.get(
                            "cache_write_observed_prompt_tokens",
                            p_tok if type(raw_usage.get("cache_write_tokens")) is int else 0,
                        )
                    ),
                )

                if t_tok == 0 and (p_tok > 0 or c_tok > 0):
                    t_tok = p_tok + c_tok
                if t_tok <= 0 and p_tok <= 0 and c_tok <= 0:
                    continue
                sub_date = ev_date or cur_date
                raw_model = event.get("model")
                sub_model = (
                    raw_model.strip()
                    if isinstance(raw_model, str) and raw_model.strip()
                    else (cur_model or UNKNOWN_MODEL)
                )
                total_tokens += t_tok
                _add_day_bucket(
                    days,
                    sub_date,
                    sub_tok=t_tok,
                    prompt_tok=p_tok,
                    cached_tok=ca_tok,
                    req_cnt=1,
                    sub_prompt=p_tok,
                    sub_cached=ca_tok,
                )
                _add_day_model_bucket(
                    day_models,
                    sub_date,
                    sub_model,
                    total_tok=t_tok,
                    prompt_tok=p_tok,
                    cached_tok=ca_tok,
                    completion_tok=c_tok,
                    req_cnt=1,
                    write_tok=w_tok,
                    write_5m=w5,
                    write_1h=w1,
                    write_covered=w_cov,
                )

    except (OSError, StorageError):
        return fail()

    if not meta_loaded:
        return fail()

    _prune_zero_buckets(days, day_models)
    entry = {
        "m": fp.mtime_ns,
        "s": fp.size,
        "i": fp.ino,
        "mm": fp.manifest_mtime_ns,
        "msz": fp.manifest_size,
        "mio": fp.manifest_ino,
        "v": True,
        "ch": False,
        "cwd": cwd,
        "rm": remote,
        "wk": _workspace_key(cwd, remote),
        "ar": archived,
        "cd": created_date,
        "ma": fp.mtime,
        "mc": total_messages,
        "tt": total_tokens,
        "days": days,
        "dm": day_models,
    }
    state = {
        "meta_loaded": True,
        "days": days,
        "dm": day_models,
        "cwd": cwd,
        "rm": remote,
        "cd": created_date,
        "ar": archived,
        "cur_date": cur_date,
        "cur_model": cur_model,
        "recent_call_model": recent_call_model,
        "mc": total_messages,
        "tt": total_tokens,
        "pending": list(pending_usage) if pending_usage is not None else None,
    }
    return entry, state, covered


def _scan_session_file(path: Path, st: Any) -> dict[str, Any]:
    """扫描单个会话日志并返回缓存条目；子会话立刻跳过。

    优先复用清单里的用量摘要，只增量扫描摘要覆盖偏移之后的内容；
    ``st`` 可为日志指纹或兼容旧式 stat。
    """
    log = LocalSessionLog(path.parent)
    sid = path.stem
    fp = log.fingerprint(sid)
    if fp is None:
        # 文件不存在时用传入的 stat 信息保留一个失效占位条目
        mtime_ns = int(getattr(st, "st_mtime_ns", getattr(st, "mtime_ns", 0)))
        size = int(getattr(st, "st_size", getattr(st, "size", 0)))
        ino = int(getattr(st, "st_ino", getattr(st, "ino", 0)))
        mtime = float(getattr(st, "st_mtime", getattr(st, "mtime", 0.0)))
        fp = FileFingerprint(mtime_ns=mtime_ns, size=size, ino=ino, mtime=mtime)
    base = _fingerprint_base(fp)
    fallback_date = datetime.fromtimestamp(fp.mtime).astimezone().date().isoformat()
    summary = log.read_summary(sid, USAGE_SUMMARY_KEY, version=_USAGE_SUMMARY_VERSION)
    if summary is not None:
        entry, _, _ = _scan_usage_core(
            log,
            sid,
            fp,
            base,
            fallback_date,
            resume=summary.data,
            start_offset=summary.covered_bytes,
        )
        if entry is not None:
            return entry
    entry, _, _ = _scan_usage_core(
        log,
        sid,
        fp,
        base,
        fallback_date,
        resume=None,
        start_offset=0,
    )
    return entry if entry is not None else base


def collect_usage_summaries(
    store: SessionStore, session_ids: Sequence[str] | None = None
) -> dict[str, dict[str, Any]]:
    """为即将封存的会话生成用量摘要快照（写入清单，供冷扫描续算）。"""
    log = LocalSessionLog(store.directory)
    ids = list(session_ids) if session_ids is not None else store.list_ids()
    summaries: dict[str, dict[str, Any]] = {}
    for sid in ids:
        if not SESSION_ID_PATTERN.fullmatch(sid):
            continue
        fp = log.fingerprint(sid)
        if fp is None:
            continue
        base = _fingerprint_base(fp)
        fallback_date = datetime.fromtimestamp(fp.mtime).astimezone().date().isoformat()
        summary = log.read_summary(sid, USAGE_SUMMARY_KEY, version=_USAGE_SUMMARY_VERSION)
        entry: dict[str, Any] | None = None
        state: dict[str, Any] | None = None
        covered = 0
        if summary is not None:
            entry, state, covered = _scan_usage_core(
                log,
                sid,
                fp,
                base,
                fallback_date,
                resume=summary.data,
                start_offset=summary.covered_bytes,
            )
        if entry is None:
            entry, state, covered = _scan_usage_core(
                log,
                sid,
                fp,
                base,
                fallback_date,
                resume=None,
                start_offset=0,
            )
        if state is None:
            continue  # 子会话或损坏会话：用量扫描本身也会跳过
        summaries[sid] = {
            "v": _USAGE_SUMMARY_VERSION,
            "covered_bytes": covered,
            "data": state,
        }
    return summaries


def _refresh_entries(store: SessionStore) -> list[dict[str, Any]]:
    directory = store.directory
    cache_file = _cache_path(directory)
    with _CACHE_LOCK:
        cache = _load_cache(cache_file)
        seen: set[str] = set()
        dirty = False
        try:
            files = store.list_log_files()
        except OSError:
            return []

        for sid, fp in files:
            if not SESSION_ID_PATTERN.fullmatch(sid):
                continue
            seen.add(sid)
            existing = cache.get(sid)
            if existing is not None and (
                existing.get("m") == fp.mtime_ns
                and existing.get("s") == fp.size
                and existing.get("i") == fp.ino
                and existing.get("mm", 0) == fp.manifest_mtime_ns
                and existing.get("msz", 0) == fp.manifest_size
                and existing.get("mio", 0) == fp.manifest_ino
            ):
                continue
            cache[sid] = _scan_session_file(directory / f"{sid}.jsonl", fp)
            dirty = True

        stale = [sid for sid in cache if sid not in seen]
        if stale:
            for sid in stale:
                del cache[sid]
            dirty = True

        if dirty:
            _save_cache(cache_file, cache)

        return [entry for entry in cache.values() if entry.get("v") and not entry.get("ch")]


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _compute_streak(active_dates: set[str], ref_today: date) -> int:
    if not active_dates:
        return 0
    cursor = ref_today
    if cursor.isoformat() not in active_dates:
        cursor = ref_today - timedelta(days=1)
        if cursor.isoformat() not in active_dates:
            return 0
    streak = 0
    while cursor.isoformat() in active_dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def _build_heatmap(
    day_totals: dict[str, dict[str, int]],
    *,
    ref_today: date,
    weeks: int = HEATMAP_WEEKS,
) -> dict[str, Any]:
    # 周一 = 0 .. 周日 = 6；最后一列从本周一到本周日，未来日期填 None
    current_week_monday = ref_today - timedelta(days=ref_today.weekday())
    start_monday = current_week_monday - timedelta(weeks=weeks - 1)

    grid_dates: list[list[date | None]] = []
    positive_tokens: list[int] = []
    max_daily = 0
    active_days = 0
    active_set: set[str] = set()
    total_days = 0

    for w in range(weeks):
        col: list[date | None] = []
        monday = start_monday + timedelta(weeks=w)
        for dow in range(7):
            d = monday + timedelta(days=dow)
            if d > ref_today:
                col.append(None)
                continue
            total_days += 1
            col.append(d)
            ds = d.isoformat()
            info = day_totals.get(ds)
            tok = info["tokens"] if info else 0
            if tok > 0:
                positive_tokens.append(tok)
                if tok > max_daily:
                    max_daily = tok
            if info and (tok > 0 or info["messages"] > 0):
                active_days += 1
                active_set.add(ds)
        grid_dates.append(col)

    # 对数分位映射 1..4，避免单个极值日压平其余活跃日
    logs = sorted(math.log1p(v) for v in positive_tokens)
    all_equal = len(logs) > 0 and (logs[-1] - logs[0]) < 1e-9
    q25 = _quantile(logs, 0.25)
    q50 = _quantile(logs, 0.50)
    q75 = _quantile(logs, 0.75)

    def _level(tok: int) -> int:
        if tok <= 0:
            return 0
        if all_equal:
            return 4
        lv = math.log1p(tok)
        if lv <= q25:
            return 1
        if lv <= q50:
            return 2
        if lv <= q75:
            return 3
        return 4

    weeks_payload: list[list[dict[str, Any] | None]] = []
    months_payload: list[dict[str, Any]] = []
    last_month: int | None = None
    for col_idx, col in enumerate(grid_dates):
        first_valid = next((d for d in col if d is not None), None)
        if first_valid is not None and first_valid.month != last_month:
            # 防止第 0 列末尾恰巧跨月导致标签紧贴重叠
            if col_idx == 1 and months_payload and months_payload[0]["col"] == 0:
                months_payload.pop(0)
            months_payload.append({"col": col_idx, "label": f"{first_valid.month}月"})
            last_month = first_valid.month
        week_cells: list[dict[str, Any] | None] = []
        for d in col:
            if d is None:
                week_cells.append(None)
                continue
            ds = d.isoformat()
            info = day_totals.get(ds)
            tok = info["tokens"] if info else 0
            week_cells.append(
                {
                    "date": ds,
                    "tokens": tok,
                    "mainTokens": info["mainTokens"] if info else 0,
                    "subagentTokens": info["subagentTokens"] if info else 0,
                    "sessions": info["sessions"] if info else 0,
                    "messages": info["messages"] if info else 0,
                    "requests": info["requests"] if info else 0,
                    "level": _level(tok),
                }
            )
        weeks_payload.append(week_cells)

    # 连续活跃天数基于全部匹配日（含超过 26 周之前的延续）
    all_active = {
        ds for ds, info in day_totals.items() if info["tokens"] > 0 or info["messages"] > 0
    }
    return {
        "weeks": weeks_payload,
        "months": months_payload,
        "totalDays": total_days,
        "activeDays": active_days,
        "maxDailyTokens": max_daily,
        "currentStreak": _compute_streak(all_active, ref_today),
    }


def _normalize_workspace_arg(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    if os.path.isabs(text):
        return _resolve_local_dir(text)
    return text


def build_usage_overview(
    store: SessionStore,
    *,
    settings: Settings | None = None,
    workspace: str | None = None,
    include_archived: bool = True,
    days: int | None = None,
    current_workspace: str | None = None,
    include_temp: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """聚合本机根会话用量统计、热力图、书籍等价换算、模型与项目排行。"""
    if days is not None and (isinstance(days, bool) or days <= 0):
        raise ValueError("days 必须是正整数或 None")

    ref_today = today if today is not None else datetime.now().astimezone().date()
    start_str: str | None = None
    end_str: str | None = None
    if days is not None:
        start_str = (ref_today - timedelta(days=days - 1)).isoformat()
        end_str = ref_today.isoformat()

    target_ws = _normalize_workspace_arg(workspace)
    current_ws = _normalize_workspace_arg(current_workspace)
    entries = _refresh_entries(store)

    def _in_window(day: str) -> bool:
        if start_str is None or end_str is None:
            return True
        return start_str <= day <= end_str

    def _entry_visible(entry: dict[str, Any]) -> bool:
        if int(entry.get("mc", 0)) <= 0 and int(entry.get("tt", 0)) <= 0:
            return False
        if not include_archived and entry.get("ar"):
            return False
        wk = str(entry.get("wk") or "")
        cwd = str(entry.get("cwd") or "")
        return not (
            not include_temp
            and entry.get("rm") is None
            and cwd
            and is_temp_workspace(cwd)
            and wk not in (target_ws, current_ws)
        )

    # 全局汇总（遵循 workspace / include_archived / days）
    active_sessions = 0
    archived_sessions = 0
    total_messages = 0
    main_tokens = 0
    sub_tokens = 0
    main_prompt = 0
    main_cached = 0
    sub_prompt = 0
    sub_cached = 0
    total_requests = 0
    active_day_set: set[str] = set()
    day_totals: dict[str, dict[str, int]] = {}
    model_totals: dict[str, list[int]] = defaultdict(lambda: [0] * 9)

    # 项目排行（遵循 include_archived / days，不随 workspace 收窄以便在「项目」页自由切换）
    project_agg: dict[str, dict[str, Any]] = {}

    for entry in entries:
        if not _entry_visible(entry):
            continue
        wk = str(entry.get("wk") or "")
        cwd = str(entry.get("cwd") or "")
        remote = entry.get("rm")
        archived = bool(entry.get("ar"))
        e_days: dict[str, list[int]] = entry.get("days") or {}
        e_day_models: dict[str, dict[str, list[int]]] = entry.get("dm") or {}

        win_main = 0
        win_sub = 0
        win_prompt = 0
        win_cached = 0
        win_main_prompt = 0
        win_main_cached = 0
        win_sub_prompt = 0
        win_sub_cached = 0
        win_msg = 0
        win_req = 0
        has_win_activity = False

        matched_days: list[tuple[str, list[int]]] = []
        for ds, bucket in e_days.items():
            if not _in_window(ds):
                continue
            b_main = int(bucket[0])
            b_sub = int(bucket[1])
            b_prompt = int(bucket[2])
            b_cached = int(bucket[3])
            b_msg = int(bucket[4])
            b_req = int(bucket[5])
            b_mp = int(bucket[6]) if len(bucket) > 6 else b_prompt
            b_mc = int(bucket[7]) if len(bucket) > 7 else b_cached
            b_sp = int(bucket[8]) if len(bucket) > 8 else 0
            b_sc = int(bucket[9]) if len(bucket) > 9 else 0
            win_main += b_main
            win_sub += b_sub
            win_prompt += b_prompt
            win_cached += b_cached
            win_main_prompt += b_mp
            win_main_cached += b_mc
            win_sub_prompt += b_sp
            win_sub_cached += b_sc
            win_msg += b_msg
            win_req += b_req
            if b_main + b_sub > 0 or b_msg > 0:
                has_win_activity = True
                matched_days.append((ds, bucket))

        if days is not None and not has_win_activity:
            continue

        # 计入项目排行
        proj = project_agg.get(wk)
        if proj is None:
            proj = {
                "workspace": wk,
                "name": _short_project_name(cwd),
                "place": cwd,
                "remote": _remote_dest(remote),
                "sessions": 0,
                "activeSessions": 0,
                "archivedSessions": 0,
                "messages": 0,
                "totalTokens": 0,
            }
            project_agg[wk] = proj
        proj["sessions"] += 1
        if archived:
            proj["archivedSessions"] += 1
        else:
            proj["activeSessions"] += 1
        proj["messages"] += win_msg
        proj["totalTokens"] += win_main + win_sub

        # 若指定了 workspace 过滤，仅匹配项目计入概览、热力图与模型
        if target_ws and wk != target_ws:
            continue

        if archived:
            archived_sessions += 1
        else:
            active_sessions += 1
        total_messages += win_msg
        main_tokens += win_main
        sub_tokens += win_sub
        main_prompt += win_main_prompt
        main_cached += win_main_cached
        sub_prompt += win_sub_prompt
        sub_cached += win_sub_cached
        total_requests += win_req

        for ds, bucket in matched_days:
            b_main = int(bucket[0])
            b_sub = int(bucket[1])
            b_msg = int(bucket[4])
            b_req = int(bucket[5])
            info = day_totals.get(ds)
            if info is None:
                info = {
                    "tokens": 0,
                    "mainTokens": 0,
                    "subagentTokens": 0,
                    "sessions": 0,
                    "messages": 0,
                    "requests": 0,
                }
                day_totals[ds] = info
            info["tokens"] += b_main + b_sub
            info["mainTokens"] += b_main
            info["subagentTokens"] += b_sub
            info["sessions"] += 1
            info["messages"] += b_msg
            info["requests"] += b_req
            active_day_set.add(ds)

        for ds, models_map in e_day_models.items():
            if not _in_window(ds):
                continue
            for model_name, mb in models_map.items():
                agg = model_totals[model_name]
                agg[0] += int(mb[0])
                agg[1] += int(mb[1])
                agg[2] += int(mb[2])
                agg[3] += int(mb[3])
                agg[4] += int(mb[4])
                for idx in range(5, 9):
                    agg[idx] += int(mb[idx])

    total_tokens = main_tokens + sub_tokens
    total_prompt = main_prompt + sub_prompt
    total_cached = main_cached + sub_cached
    cache_hit_rate = (total_cached / total_prompt) if total_prompt > 0 else None
    main_share = (main_tokens / total_tokens) if total_tokens > 0 else 0.0
    sub_share = (sub_tokens / total_tokens) if total_tokens > 0 else 0.0

    # 模型排行
    models_payload: list[dict[str, Any]] = []
    for model_name, agg in sorted(
        model_totals.items(), key=lambda kv: (-kv[1][0], -kv[1][4], kv[0])
    ):
        m_tot, m_prompt, m_cached, m_comp, m_req, m_write, m_w5, m_w1, m_wcov = agg
        if m_tot <= 0 and m_req <= 0:
            continue
        display = (
            model_display(settings, model_name)
            if (settings is not None and model_name != UNKNOWN_MODEL)
            else model_name
        )
        cost_text: str | None = None
        if settings is not None and model_name != UNKNOWN_MODEL:
            price = find_model_price(settings, model_name)
            if price is not None:
                cost = calculate_cost(
                    TokenUsage(
                        prompt_tokens=m_prompt,
                        completion_tokens=m_comp,
                        total_tokens=m_tot,
                        cached_tokens=m_cached,
                        cache_write_tokens=m_write if m_wcov or m_write else None,
                        cache_write_5m_tokens=m_w5,
                        cache_write_1h_tokens=m_w1,
                        cache_write_observed_prompt_tokens=m_wcov,
                    ),
                    price,
                )
                cost_text = format_cost(cost)
        models_payload.append(
            {
                "model": model_name,
                "displayName": display,
                "totalTokens": m_tot,
                "promptTokens": m_prompt,
                "cachedTokens": m_cached,
                "completionTokens": m_comp,
                "cacheHitRate": round(m_cached / m_prompt, 4) if m_prompt > 0 else None,
                "requests": m_req,
                "share": round(m_tot / total_tokens, 4) if total_tokens > 0 else 0.0,
                "cost": cost_text,
            }
        )

    top_known_model = next((m for m in models_payload if m["model"] != UNKNOWN_MODEL), None)

    # 项目排行
    all_proj_tokens = sum(int(p["totalTokens"]) for p in project_agg.values())
    projects_payload: list[dict[str, Any]] = []
    for proj in sorted(
        project_agg.values(),
        key=lambda p: (-int(p["totalTokens"]), -int(p["sessions"]), str(p["name"])),
    ):
        p_tok = int(proj["totalTokens"])
        projects_payload.append(
            {
                **proj,
                "share": round(p_tok / all_proj_tokens, 4) if all_proj_tokens > 0 else 0.0,
                "isSelected": bool(target_ws) and proj["workspace"] == target_ws,
                "isCurrent": bool(current_ws) and proj["workspace"] == current_ws,
            }
        )

    # 下拉筛选项：统计到的项目 + 当前工作区（确保始终可选）
    options_seen: set[str] = set()
    project_options: list[dict[str, Any]] = []
    for proj in projects_payload:
        options_seen.add(proj["workspace"])
        project_options.append(
            {
                "workspace": proj["workspace"],
                "name": proj["name"],
                "place": proj["place"],
                "remote": proj["remote"],
                "sessions": proj["sessions"],
                "totalTokens": proj["totalTokens"],
            }
        )
    if current_ws and current_ws not in options_seen:
        cur_remote, cur_place = _split_workspace_key(current_ws)
        project_options.insert(
            0,
            {
                "workspace": current_ws,
                "name": _short_project_name(cur_place),
                "place": cur_place,
                "remote": cur_remote,
                "sessions": 0,
                "totalTokens": 0,
            },
        )

    heatmap = _build_heatmap(day_totals, ref_today=ref_today, weeks=HEATMAP_WEEKS)
    # 全部时间窗口下，activeDays 为所有曾经活跃天数；指定窗口时为窗口内活跃天数
    overall_active_days = len(active_day_set)

    return {
        "filters": {
            "workspace": target_ws,
            "includeArchived": include_archived,
            "days": days,
            "startDate": start_str,
            "endDate": end_str or ref_today.isoformat(),
        },
        "totals": {
            "sessions": active_sessions + archived_sessions,
            "activeSessions": active_sessions,
            "archivedSessions": archived_sessions,
            "messages": total_messages,
            "totalTokens": total_tokens,
            "mainTokens": main_tokens,
            "subagentTokens": sub_tokens,
            "mainShare": round(main_share, 4),
            "subagentShare": round(sub_share, 4),
            "promptTokens": total_prompt,
            "cachedTokens": total_cached,
            "cacheHitRate": round(cache_hit_rate, 4) if cache_hit_rate is not None else None,
            "requests": total_requests,
            "activeDays": overall_active_days,
            "currentStreak": heatmap["currentStreak"],
            "mostUsedModel": (
                {
                    "model": top_known_model["model"],
                    "displayName": top_known_model["displayName"],
                    "totalTokens": top_known_model["totalTokens"],
                    "share": top_known_model["share"],
                }
                if top_known_model is not None
                else None
            ),
        },
        "book": book_equivalence(total_tokens),
        "heatmap": heatmap,
        "models": models_payload,
        "projects": projects_payload,
        "projectOptions": project_options,
    }
