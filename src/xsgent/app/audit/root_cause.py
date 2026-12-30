"""设计 0030 B3（P1-4）：根因频次榜、成本榜与失败恢复归因（L3 审计层）。

失败身份复用 ``agent.toolchain.replay.build_signature``；命令前缀相同不足以判重复，
需要同时核对 argv 指纹、失败签名、相关文件版本与环境。同一失败按
``session + turn + call_id`` 去重并保留多症状。中间有相关修改或新证据算恢复尝试，
没有匹配证据标为未归因。原始规则榜（R11/R18 等）保持兼容，新指标带
``definition_version``，跨口径趋势在版本变化时断开。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from xsgent.agent.cost import calculate_cost
from xsgent.agent.toolchain.replay import FailureSignature, build_signature
from xsgent.app.audit.events import EDIT_TOOLS
from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage

DEFINITION_VERSION = "rsi-root-cause-v1"
TREND_BREAK_POLICY = "break_on_definition_version_change"
CostView = Literal["with_subtree", "child_details", "root_only"]

_WS_RE = re.compile(r"\s+")
_FAILED_COMMAND_STATUSES = frozenset({"failed", "timeout", "denied"})
_FAILED_TOOL_STATUSES = frozenset({"failed", "timeout", "denied", "error"})


def normalize_definition_version(version: str | None) -> str:
    return str(version or "").strip() or DEFINITION_VERSION


def compare_definition_versions(old: str | None, new: str | None) -> dict[str, Any]:
    """跨口径趋势是否可比：definition_version 变化时断开趋势。"""
    old_v = normalize_definition_version(old)
    new_v = normalize_definition_version(new)
    return {
        "comparable": old_v == new_v,
        "old_definition_version": old_v,
        "new_definition_version": new_v,
        "policy": TREND_BREAK_POLICY,
        "reason": None if old_v == new_v else "definition_version_changed",
    }


def _norm_text(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "").strip())


def argv_fingerprint(record: Mapping[str, Any]) -> str:
    """命令 argv 指纹；仅有相同前缀不能视为同一命令。"""
    raw_argv = record.get("argv")
    if isinstance(raw_argv, list | tuple):
        material = [str(item) for item in raw_argv]
    else:
        command = str(record.get("command") or record.get("command_preview") or raw_argv or "")
        material = _norm_text(command).split(" ") if _norm_text(command) else []
    payload = json.dumps(material, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def environment_fingerprint(
    audit: Mapping[str, Any], record: Mapping[str, Any] | None = None
) -> str:
    """环境指纹：版本、harness、模型、权限、工作区与记录附加环境。"""
    raw_session = audit.get("session")
    session: Mapping[str, Any] = raw_session if isinstance(raw_session, Mapping) else {}
    rec: Mapping[str, Any] = record if record is not None else {}
    parts: dict[str, Any] = {
        "xsgent_version": str(session.get("xsgent_version") or ""),
        "harness_git_sha": str(session.get("harness_git_sha") or ""),
        "model": str(rec.get("model") or session.get("model") or ""),
        "permission": str(session.get("permission_final") or ""),
        "cwd": str(rec.get("cwd") or session.get("cwd") or ""),
        "platform": str(rec.get("platform") or session.get("platform") or ""),
    }
    if rec.get("env") is not None:
        parts["env"] = rec.get("env")
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def related_file_versions(
    audit: Mapping[str, Any], record: Mapping[str, Any] | None = None
) -> dict[str, str]:
    """相关文件版本映射（路径 → 版本摘要）。"""
    rec: Mapping[str, Any] = record if record is not None else {}
    raw_session = audit.get("session")
    session: Mapping[str, Any] = raw_session if isinstance(raw_session, Mapping) else {}
    raw = rec.get("file_versions")
    if raw is None:
        raw = session.get("file_versions")
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in sorted(raw.items(), key=lambda item: str(item[0]))}


def command_failure_signature(record: Mapping[str, Any]) -> FailureSignature:
    """命令失败签名（复用 build_signature）。"""
    case = str(record.get("case") or record.get("command_prefix") or "cmd")
    output = str(
        record.get("output")
        or record.get("error_line")
        or record.get("stderr")
        or record.get("command_preview")
        or ""
    )
    return build_signature(
        case,
        exit_code=record.get("exit_code") if isinstance(record.get("exit_code"), int) else None,
        output=output,
        rule=record.get("rule") or record.get("reason_code"),
    )


def tool_failure_signature(record: Mapping[str, Any]) -> FailureSignature:
    """工具失败签名（复用 build_signature）。"""
    case = str(record.get("case") or record.get("tool") or "tool")
    output = str(
        record.get("output")
        or record.get("error_line")
        or record.get("message")
        or record.get("error")
        or ""
    )
    exit_code = record.get("exit_code")
    return build_signature(
        case,
        exit_code=exit_code if isinstance(exit_code, int) else None,
        output=output,
        rule=record.get("rule") or record.get("reason_code"),
    )


def failure_identity(
    audit: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    kind: str = "command",
) -> dict[str, Any]:
    """构造一次失败的完整身份：argv 指纹、失败签名、相关文件版本与环境。"""
    signature = (
        command_failure_signature(record) if kind == "command" else tool_failure_signature(record)
    )
    argv_fp = argv_fingerprint(record)
    env_fp = environment_fingerprint(audit, record)
    versions = related_file_versions(audit, record)
    dup_payload = {
        "argv_fingerprint": argv_fp if kind == "command" else "",
        "signature_fingerprint": signature.fingerprint(),
        "file_versions": versions,
        "environment": env_fp,
    }
    duplicate_key = hashlib.sha256(
        json.dumps(dup_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]
    return {
        "kind": kind,
        "argv_fingerprint": argv_fp,
        "signature": signature.model_dump(),
        "signature_fingerprint": signature.fingerprint(),
        "file_versions": versions,
        "environment": env_fp,
        "duplicate_key": duplicate_key,
    }


def command_failure_identity(audit: Mapping[str, Any], record: Mapping[str, Any]) -> dict[str, Any]:
    return failure_identity(audit, record, kind="command")


def _symptom_values(record: Mapping[str, Any], *, kind: str) -> set[str]:
    symptoms: set[str] = set()
    for key in ("symptom", "rule", "reason_code", "error_kind"):
        value = record.get(key)
        if value:
            symptoms.add(str(value))
    raw_list = record.get("symptoms")
    if isinstance(raw_list, list | tuple):
        symptoms.update(str(item) for item in raw_list if str(item).strip())
    if kind == "tool" and record.get("tool"):
        symptoms.add(str(record["tool"]))
    return symptoms


def _timeline_label(item: Mapping[str, Any]) -> str:
    return str(item.get("label") or item.get("tool") or "")


def _collect_session_occurrences(audit: Mapping[str, Any]) -> list[dict[str, Any]]:
    """抽取单会话去重失败出现（同 session+turn+call_id 合并多症状）。"""
    raw_session = audit.get("session")
    session: Mapping[str, Any] = raw_session if isinstance(raw_session, Mapping) else {}
    sid = str(session.get("id") or "unknown")
    cmd_records = list((audit.get("commands") or {}).get("records") or [])
    timeline = list(audit.get("timeline") or [])

    timeline_index_by_call: dict[tuple[str, str], int] = {}
    for idx, item in enumerate(timeline):
        if not isinstance(item, Mapping):
            continue
        call_id = str(item.get("call_id") or "")
        turn_id = str(item.get("turn_id") or "")
        if call_id:
            timeline_index_by_call.setdefault((turn_id, call_id), idx)

    # key -> occurrence with primary record/kind and merged symptoms
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _merge(
        record: Mapping[str, Any],
        *,
        kind: str,
        source: str,
        seq: int,
        timeline_idx: int | None,
        call_id: str,
        turn_id: str,
    ) -> None:
        occurred_call = call_id or f"noid-{turn_id}-{seq}"
        key = (sid, turn_id, occurred_call)
        existing = by_key.get(key)
        if existing is None:
            identity = failure_identity(audit, record, kind=kind)
            existing = {
                "key": key,
                "session_id": sid,
                "turn_id": turn_id,
                "call_id": occurred_call,
                "kind": kind,
                "source": source,
                "seq": seq,
                "timeline_idx": timeline_idx,
                "record": dict(record),
                "identity": identity,
                "symptoms": set(),
                "first_seq": seq,
            }
            by_key[key] = existing
        elif existing["kind"] != "command" and kind == "command":
            # 命令记录比时间线/tool 记录信息更完整，替换主记录但保留症状
            existing["kind"] = kind
            existing["record"] = dict(record)
            existing["identity"] = failure_identity(audit, record, kind=kind)
        if timeline_idx is not None and existing.get("timeline_idx") is None:
            existing["timeline_idx"] = timeline_idx
        existing["symptoms"].update(_symptom_values(record, kind=kind))

    for seq, rec in enumerate(cmd_records):
        if not isinstance(rec, Mapping):
            continue
        status = str(rec.get("status") or "").lower()
        if status not in _FAILED_COMMAND_STATUSES:
            continue
        turn_id = str(rec.get("turn_id") or "")
        call_id = str(rec.get("call_id") or "")
        _merge(
            rec,
            kind="command",
            source="command",
            seq=seq,
            timeline_idx=timeline_index_by_call.get((turn_id, call_id)),
            call_id=call_id,
            turn_id=turn_id,
        )

    for seq, item in enumerate(timeline):
        if not isinstance(item, Mapping) or item.get("kind") != "tool":
            continue
        status = str(item.get("status") or "").lower()
        if status not in _FAILED_TOOL_STATUSES:
            continue
        turn_id = str(item.get("turn_id") or "")
        call_id = str(item.get("call_id") or "")
        record = {"tool": _timeline_label(item), **dict(item)}
        _merge(
            record,
            kind="tool",
            source="timeline",
            seq=len(cmd_records) + seq,
            timeline_idx=seq,
            call_id=call_id,
            turn_id=turn_id,
        )

    occurrences = sorted(by_key.values(), key=lambda item: (item["seq"], item["timeline_idx"] or 0))
    for idx, occ in enumerate(occurrences):
        record = occ["record"]
        identity = occ["identity"]
        signature = FailureSignature.model_validate(identity["signature"])
        failure_seq = occ["seq"]
        failure_tl = occ.get("timeline_idx")
        recovered = False
        attempted = False
        recovery_evidence: list[str] = []
        related_paths = set(identity["file_versions"])
        # 扫描后续命令记录：同 argv/前缀成功或验证通过算恢复证据
        for later in cmd_records[failure_seq + 1 :]:
            if not isinstance(later, Mapping):
                continue
            status = str(later.get("status") or "").lower()
            later_prefix = str(later.get("command_prefix") or "")
            prefix = str(record.get("command_prefix") or "")
            later_argv = argv_fingerprint(later)
            if status in ("ok", "dedup_hit"):
                if later.get("is_verify") and status == "ok":
                    recovered = True
                    recovery_evidence.append("verification_passed")
                    break
                if later_argv == identity["argv_fingerprint"] or (
                    later_prefix and later_prefix == prefix
                ):
                    recovered = True
                    recovery_evidence.append("same_command_success")
                    break
                if later_argv != identity["argv_fingerprint"]:
                    attempted = True
                    recovery_evidence.append("new_evidence")
            elif status in _FAILED_COMMAND_STATUSES:
                later_identity = command_failure_identity(audit, later)
                if later_identity["duplicate_key"] != identity["duplicate_key"]:
                    attempted = True
                    recovery_evidence.append("new_failure_evidence")
        # 扫描后续编辑事件（相关文件修改算恢复尝试）
        for tl_idx, item in enumerate(timeline):
            if not isinstance(item, Mapping) or item.get("kind") != "tool":
                continue
            label = _timeline_label(item)
            if label not in EDIT_TOOLS:
                continue
            item_status = str(item.get("status") or "ok").lower()
            if item_status not in ("ok", "dedup_hit"):
                continue
            if failure_tl is None:
                # 无法定位时间线顺序时不猜测恢复，保留未归因
                continue
            if tl_idx <= failure_tl:
                continue
            item_paths = {
                str(p) for p in (item.get("paths") or item.get("target_paths") or []) if str(p)
            }
            if related_paths and item_paths and not (related_paths & item_paths):
                continue
            attempted = True
            recovery_evidence.append("related_edit")
        if recovered:
            recovery_status = "recovered"
        elif attempted:
            recovery_status = "attempted"
        else:
            recovery_status = "unattributed"
        occ["symptoms"].update(_symptom_values(record, kind=occ["kind"]))
        if str(record.get("rule") or ""):
            occ["symptoms"].add(str(record.get("rule")))
        occ["signature"] = signature
        occ["recovery_status"] = recovery_status
        occ["recovery_evidence"] = sorted(set(recovery_evidence))
        occ["symptom_list"] = sorted(occ["symptoms"])
        occ["order"] = idx
    return occurrences


def build_root_cause_board(audits: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """构建根因频次榜（按失败签名聚合，保留多症状与恢复归因）。"""
    clusters: dict[str, dict[str, Any]] = {}
    for audit in audits:
        for occ in _collect_session_occurrences(audit):
            sig: FailureSignature = occ["signature"]
            fp = sig.fingerprint()
            cluster = clusters.setdefault(
                fp,
                {
                    "cluster_key": f"rc:{fp[:16]}",
                    "definition_version": DEFINITION_VERSION,
                    "signature": sig.model_dump(),
                    "signature_fingerprint": fp,
                    "label": (
                        f"{sig.case or 'unknown'} · {sig.rule or sig.exit_code or 'unknown'}"
                    ),
                    "symptoms": set(),
                    "occurrences": 0,
                    "duplicate_occurrences": 0,
                    "recovered_occurrences": 0,
                    "recovery_attempts": 0,
                    "unattributed_occurrences": 0,
                    "affected_tasks": set(),
                    "affected_sessions": set(),
                    "argv_fingerprints": set(),
                    "environments": set(),
                    "related_file_versions": set(),
                    "duplicate_keys": set(),
                    "evidence_refs": [],
                },
            )
            identity = occ["identity"]
            cluster["occurrences"] += 1
            dup_key = identity["duplicate_key"]
            if dup_key in cluster["duplicate_keys"]:
                cluster["duplicate_occurrences"] += 1
            cluster["duplicate_keys"].add(dup_key)
            cluster["symptoms"].update(occ["symptom_list"])
            status = occ["recovery_status"]
            if status == "recovered":
                cluster["recovered_occurrences"] += 1
            elif status == "attempted":
                cluster["recovery_attempts"] += 1
            else:
                cluster["unattributed_occurrences"] += 1
            task_key = occ["turn_id"] or occ["call_id"]
            cluster["affected_tasks"].add(f"{occ['session_id']}:{task_key}")
            cluster["affected_sessions"].add(occ["session_id"])
            if occ["kind"] == "command":
                cluster["argv_fingerprints"].add(identity["argv_fingerprint"])
            cluster["environments"].add(identity["environment"])
            if identity["file_versions"]:
                cluster["related_file_versions"].add(
                    json.dumps(identity["file_versions"], ensure_ascii=False, sort_keys=True)
                )
            if len(cluster["evidence_refs"]) < 5:
                cluster["evidence_refs"].append(
                    f"{occ['session_id']}:{occ['turn_id']}:{occ['call_id']}"
                )
    rows: list[dict[str, Any]] = []
    for cluster in clusters.values():
        rows.append(
            {
                "cluster_key": cluster["cluster_key"],
                "definition_version": cluster["definition_version"],
                "label": cluster["label"],
                "signature": cluster["signature"],
                "signature_fingerprint": cluster["signature_fingerprint"],
                "symptoms": sorted(cluster["symptoms"]),
                "symptom_count": len(cluster["symptoms"]),
                "occurrences": cluster["occurrences"],
                "duplicate_occurrences": cluster["duplicate_occurrences"],
                "recovered_occurrences": cluster["recovered_occurrences"],
                "recovery_attempts": cluster["recovery_attempts"],
                "unattributed_occurrences": cluster["unattributed_occurrences"],
                "recovery_attribution": {
                    "recovered": cluster["recovered_occurrences"],
                    "attempted": cluster["recovery_attempts"],
                    "unattributed": cluster["unattributed_occurrences"],
                },
                "affected_tasks": len(cluster["affected_tasks"]),
                "affected_sessions": sorted(cluster["affected_sessions"]),
                "argv_fingerprints": sorted(cluster["argv_fingerprints"]),
                "environments": sorted(cluster["environments"]),
                "related_file_versions": sorted(cluster["related_file_versions"]),
                "evidence_refs": cluster["evidence_refs"],
            }
        )
    rows.sort(key=lambda row: (-row["occurrences"], row["cluster_key"]))
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank
    return rows


def extract_logical_requests(
    session_id: str, events: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """从会话事件抽取主会话逻辑请求成本样本（按 request_id 去重）。"""
    out: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping) or ev.get("type") != "llm/call":
            continue
        step = ev.get("step")
        turn_id = ev.get("turn_id")
        purpose = str(ev.get("purpose") or "main")
        explicit_id = ev.get("request_id") or ev.get("call_id")
        if explicit_id:
            request_id = str(explicit_id)
            identity_basis = "explicit"
        elif ev.get("event_id"):
            request_id = f"{session_id}:ev:{ev['event_id']}"
            identity_basis = "event"
        elif purpose == "main" and turn_id is not None and step is not None:
            request_id = f"{session_id}:{turn_id}:{step}"
            identity_basis = "legacy_main_step"
        else:
            request_id = f"{session_id}:local:{idx}:{purpose}"
            identity_basis = "legacy_observation"
        raw_usage = ev.get("usage")
        usage: dict[str, Any] = dict(raw_usage) if isinstance(raw_usage, Mapping) else {}
        out.append(
            {
                "request_id": request_id,
                "session_id": session_id,
                "task_id": str(ev.get("task_id") or turn_id or "unknown"),
                "turn_id": turn_id,
                "purpose": purpose,
                "identity_basis": identity_basis,
                "usage": usage,
                "model": ev.get("model"),
                "duration_ms": ev.get("duration_ms", 0),
                "evidence_refs": [f"llm/call:{turn_id or ''}:{step if step is not None else ''}"],
                "primary_cause": ev.get("primary_cause") or "unattributed",
                "secondary_causes": list(ev.get("secondary_causes") or []),
            }
        )
    return out


def _int_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    if isinstance(value, int | float):
        return max(0, int(value))
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _request_identity(request: Mapping[str, Any]) -> str:
    rid = str(
        request.get("request_id")
        or request.get("logical_request_id")
        or request.get("call_id")
        or ""
    ).strip()
    if rid:
        return rid
    return ":".join(
        str(request.get(key) or "") for key in ("session_id", "task_id", "turn_id", "step")
    )


def _request_tokens(request: Mapping[str, Any]) -> dict[str, Any]:
    usage = request.get("usage")
    token_source: Mapping[str, Any] = usage if isinstance(usage, Mapping) and usage else request
    prompt = _int_value(token_source.get("prompt_tokens", token_source.get("input_tokens")))
    cached = _int_value(
        token_source.get("cached_tokens", token_source.get("cache_read_input_tokens"))
    )
    completion = _int_value(
        token_source.get("completion_tokens", token_source.get("output_tokens"))
    )
    reasoning = _int_value(token_source.get("reasoning_tokens"))
    measured_keys = (
        "prompt_tokens",
        "input_tokens",
        "completion_tokens",
        "output_tokens",
        "total_tokens",
        "cached_tokens",
        "uncached_prompt_tokens",
    )
    measured = any(key in token_source for key in measured_keys)
    uncached_raw = token_source.get("uncached_prompt_tokens")
    uncached = _int_value(uncached_raw) if uncached_raw is not None else max(0, prompt - cached)
    estimate_only = not measured and any(
        key in request for key in ("estimated_tokens", "char_estimate", "chars")
    )
    return {
        "measured": measured,
        "uncached_input_tokens": uncached,
        "output_tokens": completion,
        "reasoning_tokens": reasoning,
        "duration_ms": _int_value(request.get("duration_ms", request.get("exec_ms"))),
        "estimate_only": estimate_only,
    }


def _priceable_usage(request: Mapping[str, Any], rate: ModelPrice) -> TokenUsage | None:
    """A measured total alone is insufficient for split input/output tariffs."""
    raw = request.get("usage")
    source = raw if isinstance(raw, Mapping) and raw else request
    prompt = source.get("prompt_tokens", source.get("input_tokens"))
    output = source.get("completion_tokens", source.get("output_tokens"))
    if type(prompt) is not int or type(output) is not int or prompt < 0 or output < 0:
        return None
    cached = source.get("cached_tokens", source.get("cache_read_input_tokens"))
    coverage = source.get("cache_observed_prompt_tokens")
    # Missing cache accounting makes a discounted rate ambiguous, not free
    # and not a proven zero hit. A single undifferentiated input tariff does
    # not need the cache split.
    discounted = (
        rate.cached_input_per_million is not None
        and rate.cached_input_per_million != rate.input_per_million
    )
    if cached is None:
        if discounted and prompt:
            return None
        cached = 0
    if type(cached) is not int or not 0 <= cached <= prompt:
        return None
    if (
        discounted
        and prompt
        and (
            source.get("cache_reported") is False
            or (coverage is not None and (type(coverage) is not int or coverage != prompt))
        )
    ):
        return None
    for field in ("cache_write_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens"):
        v = source.get(field)
        if v is not None and (type(v) is not int or v < 0):
            return None
    usage = TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=output,
        cached_tokens=cached,
        cache_write_tokens=source.get("cache_write_tokens"),
        cache_write_5m_tokens=source.get("cache_write_5m_tokens"),
        cache_write_1h_tokens=source.get("cache_write_1h_tokens"),
    )
    return usage if usage.cache_write_price_known(rate) else None


def _resolve_root_task(task_id: str, parent_by_task: Mapping[str, str]) -> str:
    seen: set[str] = set()
    current = task_id
    while current in parent_by_task and parent_by_task[current] != current:
        if current in seen:
            break
        seen.add(current)
        current = parent_by_task[current]
    return current


def _collect_requests(
    audits: Sequence[Mapping[str, Any]],
    logical_requests: Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    requests: list[Mapping[str, Any]] = []
    for req in logical_requests or ():
        if isinstance(req, Mapping):
            requests.append(req)
    for audit in audits:
        extra = audit.get("logical_requests")
        if isinstance(extra, list | tuple):
            sid = str((audit.get("session") or {}).get("id") or "")
            for req in extra:
                if not isinstance(req, Mapping):
                    continue
                if sid and not req.get("session_id"):
                    requests.append({**req, "session_id": sid})
                else:
                    requests.append(req)
    return requests


def build_cost_leaderboard(
    audits: Sequence[Mapping[str, Any]],
    *,
    logical_requests: Sequence[Mapping[str, Any]] | None = None,
    page: int = 1,
    page_size: int = 10,
    view: CostView = "with_subtree",
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """构建分页成本榜：按逻辑请求 ID 去重，主因/次因分列，字符估算不入账。"""
    if view not in ("with_subtree", "child_details", "root_only"):
        view = "with_subtree"
    page = max(1, int(page))
    page_size = max(1, min(50, int(page_size)))
    raw_requests = _collect_requests(audits, logical_requests)

    # 逻辑请求去重：同 request_id 只计一次（优先保留有实测 usage 的记录）
    deduped: dict[tuple[str, str], Mapping[str, Any]] = {}
    deduplicated_requests = 0
    for req in raw_requests:
        rid = (str(req.get("session_id") or ""), _request_identity(req))
        existing = deduped.get(rid)
        if existing is None:
            deduped[rid] = req
            continue
        deduplicated_requests += 1
        if not _request_tokens(existing)["measured"] and _request_tokens(req)["measured"]:
            deduped[rid] = req

    requests = list(deduped.values())
    parent_by_task: dict[str, str] = {}
    for req in requests:
        task_id = str(req.get("task_id") or req.get("turn_id") or "unknown")
        parent = req.get("parent_task_id") or req.get("parent_id")
        if parent and str(parent) != task_id:
            parent_by_task[task_id] = str(parent)

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    totals = {
        "requests": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "duration_ms_total": 0,
        "child_requests_included": 0,
        "excluded_child_requests": 0,
        "unmeasured_requests": 0,
        "estimate_only_excluded": 0,
    }
    all_tasks: set[str] = set()
    for req in requests:
        task_id = str(req.get("task_id") or req.get("turn_id") or "unknown")
        parent = req.get("parent_task_id") or req.get("parent_id")
        is_child = bool(parent) and str(parent) != task_id
        if view == "root_only" and is_child:
            totals["excluded_child_requests"] += 1
            continue
        root_task = _resolve_root_task(task_id, parent_by_task)
        token_info = _request_tokens(req)
        duration_ms = token_info["duration_ms"]
        primary = str(req.get("primary_cause") or "unattributed").strip() or "unattributed"
        secondary_raw = req.get("secondary_causes") or req.get("causes") or ()
        if isinstance(secondary_raw, str):
            secondary_list = [secondary_raw]
        else:
            secondary_list = [str(item) for item in secondary_raw if str(item).strip()]
        secondary = [item for item in dict.fromkeys(secondary_list) if item != primary]

        # 含子树视图与仅根视图均按主因聚合；子任务成本归并到根任务影响范围
        group_task = task_id if view == "child_details" else ""
        key = (primary, group_task)
        bucket = buckets.setdefault(
            key,
            {
                "primary_cause": primary,
                "task_id": group_task or None,
                "requests": 0,
                "logical_request_ids": [],
                "uncached_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "duration_ms_total": 0,
                "task_ids": set(),
                "secondary": Counter(),
                "measured_requests": 0,
                "usd_costs": [],
                "evidence_refs": set(),
            },
        )
        bucket["requests"] += 1
        if len(bucket["logical_request_ids"]) < 5:
            bucket["logical_request_ids"].append(_request_identity(req))
        bucket["uncached_input_tokens"] += token_info["uncached_input_tokens"]
        bucket["output_tokens"] += token_info["output_tokens"]
        bucket["reasoning_tokens"] += token_info["reasoning_tokens"]
        bucket["duration_ms_total"] += duration_ms
        scope_task = root_task if view == "with_subtree" else task_id
        bucket["task_ids"].add(scope_task)
        all_tasks.add(scope_task)
        if token_info["measured"]:
            bucket["measured_requests"] += 1
            rate = prices.get(str(req.get("model") or "")) if prices is not None else None
            if rate is not None and rate.currency.upper() == "USD":
                usage = _priceable_usage(req, rate)
                if usage is not None:
                    cost = calculate_cost(usage, rate).total_cost
                    if math.isfinite(cost) and cost >= 0:
                        bucket["usd_costs"].append(cost)
        else:
            totals["unmeasured_requests"] += 1
        if token_info["estimate_only"]:
            totals["estimate_only_excluded"] += 1
        for item in secondary:
            bucket["secondary"][item] += 1
        refs = req.get("evidence_refs") or ()
        if isinstance(refs, str):
            refs = [refs]
        for ref in refs:
            if str(ref).strip():
                bucket["evidence_refs"].add(str(ref))
        totals["requests"] += 1
        totals["uncached_input_tokens"] += token_info["uncached_input_tokens"]
        totals["output_tokens"] += token_info["output_tokens"]
        totals["reasoning_tokens"] += token_info["reasoning_tokens"]
        totals["duration_ms_total"] += duration_ms
        if is_child:
            totals["child_requests_included"] += 1

    rows: list[dict[str, Any]] = []
    for bucket in buckets.values():
        measured_count = bucket["measured_requests"]
        total_count = bucket["requests"]
        coverage = round(measured_count / total_count, 4) if total_count else 0.0
        base = (
            "measured"
            if total_count > 0 and measured_count == total_count
            else ("partial" if measured_count > 0 else "unknown")
        )
        refs = sorted(bucket["evidence_refs"])
        reuse_status = (
            "reusable"
            if base == "measured" and refs
            else ("needs_review" if refs else "not_reusable")
        )
        rows.append(
            {
                "primary_cause": bucket["primary_cause"],
                "secondary_causes": [
                    {"cause": cause, "requests": count}
                    for cause, count in sorted(bucket["secondary"].items())
                ],
                "task_id": bucket["task_id"],
                "definition_version": DEFINITION_VERSION,
                "requests": total_count,
                "logical_request_ids": bucket["logical_request_ids"],
                "uncached_input_tokens": bucket["uncached_input_tokens"],
                "output_tokens": bucket["output_tokens"],
                "reasoning_tokens": bucket["reasoning_tokens"],
                "duration_ms_total": bucket["duration_ms_total"],
                "affected_tasks": len(bucket["task_ids"]),
                "task_ids": sorted(bucket["task_ids"])[:10],
                "evidence_quality": {
                    "basis": base,
                    "measured_requests": measured_count,
                    "total_requests": total_count,
                    "coverage": coverage,
                    "evidence_refs": refs[:5],
                },
                "reusable": reuse_status == "reusable",
                "reuse_status": reuse_status,
                "character_estimate_excluded": True,
                **(
                    {
                        "known_cost_usd": round(math.fsum(bucket["usd_costs"]), 8)
                        if bucket["usd_costs"]
                        else None,
                        "priced_requests": len(bucket["usd_costs"]),
                        "unpriced_requests": total_count - len(bucket["usd_costs"]),
                    }
                    if prices is not None
                    else {}
                ),
            }
        )
    rows.sort(
        key=lambda row: (
            -(row["uncached_input_tokens"] + row["output_tokens"]),
            -row["duration_ms_total"],
            row["primary_cause"],
            str(row.get("task_id") or ""),
        )
    )
    total_rows = len(rows)
    total_pages = (total_rows + page_size - 1) // page_size if total_rows else 1
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    # Session-level operational evidence is useful context, not causal proof
    # that a particular request was wasted. Keep it separate from cost buckets.
    observations: dict[str, set[str]] = {}
    for idx, audit in enumerate(audits):
        sess = audit.get("session")
        sid = str((sess.get("id") if isinstance(sess, Mapping) else None) or f"row:{idx}")
        for tag in classify_operational_waste_tags(audit):
            observations.setdefault(tag, set()).add(sid)

    return {
        "definition_version": DEFINITION_VERSION,
        "view": view,
        "views_mutually_exclusive": True,
        "exclusive_views": ["with_subtree", "child_details", "root_only"],
        "scope_note": (
            "父任务含子树与子任务明细为互斥视图；切换视图会重算合计，不能将两视图相加。"
        ),
        "page": page,
        "page_size": page_size,
        "total": total_rows,
        "total_pages": total_pages,
        "has_more": page < total_pages,
        "next_page": page + 1 if page < total_pages else None,
        "deduplicated_requests": deduplicated_requests,
        "identity_basis": dict(
            Counter(str(r.get("identity_basis") or "unknown") for r in requests)
        ),
        "operational_observations": {
            tag: len(sessions) for tag, sessions in sorted(observations.items())
        },
        "character_estimate_excluded": True,
        "totals": {**totals, "affected_tasks": len(all_tasks)},
        "items": page_rows,
    }


def classify_operational_waste_tags(audit: Mapping[str, Any]) -> list[str]:
    """为非报错型长会话补充可解释成本归因标签（设计 0043 A13）。"""
    tags: list[str] = []
    ctx = audit.get("context_and_cache")
    if isinstance(ctx, Mapping):
        compactions = ctx.get("compactions")
        comp_cnt = (
            len(compactions)
            if isinstance(compactions, list)
            else _int_value(ctx.get("compaction_count"))
        )
        if comp_cnt >= 2:
            tags.append("compaction_churn")
        ct = ctx.get("context_trimmed")
        if isinstance(ct, Mapping) and (
            _int_value(ct.get("hard_trim_calls")) > 0
            or _int_value(ct.get("dropped_turns_total")) > 0
            or _int_value(ct.get("dropped_messages_total")) > 0
        ):
            tags.append("hard_context_loss")
    outcome = audit.get("outcome_and_rework")
    nested_friction = outcome.get("user_friction") if isinstance(outcome, Mapping) else None
    friction = (
        nested_friction if isinstance(nested_friction, Mapping) else audit.get("user_friction")
    )
    if isinstance(friction, Mapping) and _int_value(friction.get("interjections")) >= 2:
        tags.append("user_interjection")
    late_cancels = 0
    if isinstance(friction, Mapping) and friction.get("cancellations_late") is not None:
        late_cancels = _int_value(friction.get("cancellations_late"))
    else:
        cancels = audit.get("cancellations")
        if isinstance(cancels, Mapping):
            late_cancels = _int_value(cancels.get("late_count"))
    if late_cancels >= 1:
        tags.append("late_cancellation")
    return tags
