"""设计 0030 P2-1：根因簇到回归 Eval 的脱敏候选与关联闭环（L3 审计层）。

建立 ``cluster_key + definition_version → eval_id → baseline_commit →
candidate_commit → result_ref`` 关联；旧版能稳定复现、新版同一验收通过且真实
观察期无同因回归才标已验证修复；重现时重开；保留原 81 簇映射，不自动覆盖
审核状态；需人工批准的外部操作使用本地模拟。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.app.audit.root_cause import DEFINITION_VERSION, normalize_definition_version

EVAL_LINK_SCHEMA_VERSION = "1"
DEFAULT_CANDIDATE_LIMIT = 15
LEGACY_CLUSTER_MAP_KEY = "legacy_cluster_map"


def select_eval_candidates(
    root_cause_board: Sequence[Mapping[str, Any]],
    *,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
) -> list[dict[str, Any]]:
    """按根因榜排序选前 15 项（不足按实际数量）；外部需人工批准操作标本地模拟。"""
    max_items = max(0, int(limit))
    ordered = sorted(
        (row for row in root_cause_board if isinstance(row, Mapping)),
        key=lambda row: (int(row.get("rank") or 10**9), -int(row.get("occurrences") or 0)),
    )
    selected: list[dict[str, Any]] = []
    for row in ordered[:max_items]:
        requires_manual = bool(
            row.get("requires_manual_approval")
            or row.get("external_operation")
            or row.get("needs_external_approval")
        )
        selected.append(
            {
                "cluster_key": str(row.get("cluster_key") or ""),
                "definition_version": normalize_definition_version(
                    str(row.get("definition_version") or DEFINITION_VERSION)
                ),
                "label": str(row.get("label") or ""),
                "rank": row.get("rank"),
                "occurrences": int(row.get("occurrences") or 0),
                "requires_manual_approval": requires_manual,
                "local_simulation": requires_manual,
                "redaction": "strict",
                "skeleton_source": "to_eval.generate_eval_skeleton",
            }
        )
    return selected


def eval_link_path(base_dir: Path | str = ".xsgent") -> Path:
    return Path(base_dir) / "rsi-eval-links.json"


def load_eval_links(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {
            "schema_version": EVAL_LINK_SCHEMA_VERSION,
            "links": [],
            LEGACY_CLUSTER_MAP_KEY: {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("schema_version", EVAL_LINK_SCHEMA_VERSION)
    if not isinstance(data.get("links"), list):
        data["links"] = []
    if not isinstance(data.get(LEGACY_CLUSTER_MAP_KEY), dict):
        data.setdefault(LEGACY_CLUSTER_MAP_KEY, {})
    return data


def save_eval_links(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _find_link(
    links: list[dict[str, Any]],
    *,
    cluster_key: str,
    definition_version: str,
    eval_id: str | None = None,
) -> dict[str, Any] | None:
    for link in links:
        if (
            link.get("cluster_key") == cluster_key
            and normalize_definition_version(link.get("definition_version"))
            == normalize_definition_version(definition_version)
            and (eval_id is None or link.get("eval_id") == eval_id)
        ):
            return link
    return None


def lookup_eval_link(
    path: Path,
    *,
    cluster_key: str,
    definition_version: str,
    eval_id: str | None = None,
) -> dict[str, Any] | None:
    """按 cluster_key + definition_version（可选 eval_id）查关联链。"""
    doc = load_eval_links(path)
    return _find_link(
        doc["links"],
        cluster_key=cluster_key,
        definition_version=definition_version,
        eval_id=eval_id,
    )


def upsert_eval_link(
    path: Path,
    *,
    cluster_key: str,
    definition_version: str,
    eval_id: str,
    baseline_commit: str | None = None,
    candidate_commit: str | None = None,
    result_ref: str | None = None,
    old_reproduces: bool | None = None,
    new_acceptance_passes: bool | None = None,
    observation_no_regression: bool | None = None,
    review_status: str | None = None,
    local_simulation: bool = False,
    reproduces_again: bool = False,
) -> dict[str, Any]:
    """登记/更新 Eval 关联链；只有三条验证证据齐备才标已验证修复。

    不自动覆盖已有审核状态，保留既有 legacy 81 簇映射。
    """
    doc = load_eval_links(path)
    links = doc["links"]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    version = normalize_definition_version(definition_version)
    link = _find_link(links, cluster_key=cluster_key, definition_version=version, eval_id=eval_id)
    if link is None:
        link = {
            "cluster_key": cluster_key,
            "definition_version": version,
            "eval_id": eval_id,
            "baseline_commit": None,
            "candidate_commit": None,
            "result_ref": None,
            "verification": {
                "old_reproduces": None,
                "new_acceptance_passes": None,
                "observation_no_regression": None,
            },
            "status": "candidate",
            "verified_fix": False,
            "reopened": False,
            "reopen_count": 0,
            "review_status": "unreviewed",
            "local_simulation": bool(local_simulation),
            "history": [],
        }
        links.append(link)
    # 保留已有映射字段，不因更新丢失
    if baseline_commit is not None:
        link["baseline_commit"] = baseline_commit
    if candidate_commit is not None:
        link["candidate_commit"] = candidate_commit
    if result_ref is not None:
        link["result_ref"] = result_ref
    link["local_simulation"] = bool(link.get("local_simulation")) or bool(local_simulation)
    verification = link.setdefault(
        "verification",
        {
            "old_reproduces": None,
            "new_acceptance_passes": None,
            "observation_no_regression": None,
        },
    )
    if old_reproduces is not None:
        verification["old_reproduces"] = bool(old_reproduces)
    if new_acceptance_passes is not None:
        verification["new_acceptance_passes"] = bool(new_acceptance_passes)
    if observation_no_regression is not None:
        verification["observation_no_regression"] = bool(observation_no_regression)
    # 审核状态不被自动覆盖：已有非 unreviewed 状态始终保留，除非显式传入且原为空
    if review_status is not None and str(link.get("review_status") or "unreviewed") in (
        "unreviewed",
        "",
    ):
        link["review_status"] = review_status

    was_verified = bool(link.get("verified_fix")) or link.get("status") == "verified_fix"
    verification_complete = (
        verification.get("old_reproduces") is True
        and verification.get("new_acceptance_passes") is True
        and verification.get("observation_no_regression") is True
    )
    failed_after_verify = (
        was_verified
        and verification.get("old_reproduces") is True
        and not (
            verification.get("new_acceptance_passes") is True
            and verification.get("observation_no_regression") is True
        )
    )
    if reproduces_again or failed_after_verify:
        link["status"] = "reopened"
        link["reopened"] = True
        link["verified_fix"] = False
        link["reopen_count"] = int(link.get("reopen_count") or 0) + 1
    else:
        link["verified_fix"] = verification_complete
        link["status"] = "verified_fix" if verification_complete else "in_progress"
        if verification_complete:
            link["reopened"] = False
    link["updated_at"] = now
    history = link.setdefault("history", [])
    history.append(
        {
            "at": now,
            "status": link["status"],
            "baseline_commit": link.get("baseline_commit"),
            "candidate_commit": link.get("candidate_commit"),
            "result_ref": link.get("result_ref"),
            "verification": dict(verification),
        }
    )
    save_eval_links(path, doc)
    return link


def mark_eval_reproduced(
    path: Path,
    *,
    cluster_key: str,
    definition_version: str,
    eval_id: str,
) -> dict[str, Any] | None:
    """观察期再次复现同一根因：重开关联状态。"""
    link = lookup_eval_link(
        path,
        cluster_key=cluster_key,
        definition_version=definition_version,
        eval_id=eval_id,
    )
    if link is None:
        return None
    return upsert_eval_link(
        path,
        cluster_key=cluster_key,
        definition_version=definition_version,
        eval_id=eval_id,
        old_reproduces=True,
        new_acceptance_passes=False,
        observation_no_regression=False,
        reproduces_again=True,
    )
