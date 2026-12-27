"""设计 0030 P2-3：R18 用户插话分类与显式反馈统计（L3 审计层）。

插话按补充/询问/纠偏/叫停/未知标注；先人工双标记录分歧样本，再测精确率、
召回率与覆盖率。显式赞踩单独保留；没有反馈不得计入满意率分母，也不从插话
或模型推断制造满意度。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

INTERJECTION_LABELS: tuple[str, ...] = (
    "supplement",
    "question",
    "correction",
    "stop",
    "unknown",
)
INTERJECTION_LABEL_CN: dict[str, str] = {
    "supplement": "补充",
    "question": "询问",
    "correction": "纠偏",
    "stop": "叫停",
    "unknown": "未知",
}

_STOP_MARKERS = (
    "停止",
    "停下",
    "别做了",
    "不要做了",
    "不要再",
    "取消",
    "终止",
    "算了",
    "stop",
    "cancel",
    "abort",
)
_CORRECTION_MARKERS = (
    "不对",
    "错了",
    "不是这样",
    "不是这个",
    "应该",
    "改成",
    "纠正",
    "你理解错",
    "actually",
    "wrong",
    "instead",
)
_QUESTION_MARKERS = (
    "?",
    "？",
    "吗",
    "是否",
    "为什么",
    "怎么",
    "如何",
    "能不能",
    "what",
    "why",
    "how",
)
_SUPPLEMENT_MARKERS = (
    "补充",
    "顺便",
    "另外",
    "还有",
    "同时也",
    "再补充",
    "补充一下",
)
_SYSTEM_INTERJECTION_PREFIX = "[用户在你工作时补充]"


def strip_interjection_prefix(text: str) -> str:
    stripped = str(text or "").strip()
    if stripped.startswith(_SYSTEM_INTERJECTION_PREFIX):
        return stripped[len(_SYSTEM_INTERJECTION_PREFIX) :].strip()
    return stripped


def classify_interjection(text: str, *, structured_stop: bool = False) -> dict[str, Any]:
    """确定性规则分类；歧义或证据不足一律标 unknown，不制造满意度。"""
    body = strip_interjection_prefix(text)
    if not body:
        return {"label": "unknown", "confidence": "low", "method": "rule"}
    if structured_stop:
        return {"label": "stop", "confidence": "high", "method": "structured"}
    lowered = body.casefold()
    # 叫停优先级最高，避免“不要做，换方案”被误判为纠偏/补充
    if any(marker in lowered for marker in _STOP_MARKERS):
        return {"label": "stop", "confidence": "high", "method": "rule"}
    correction_hits = sum(1 for marker in _CORRECTION_MARKERS if marker in lowered)
    question_hits = sum(1 for marker in _QUESTION_MARKERS if marker in lowered)
    supplement_hits = sum(1 for marker in _SUPPLEMENT_MARKERS if marker in lowered)
    hits = {
        "correction": correction_hits,
        "question": question_hits,
        "supplement": supplement_hits,
    }
    total = correction_hits + question_hits + supplement_hits
    if total == 0:
        return {"label": "unknown", "confidence": "low", "method": "rule"}
    # 多类别同时命中且有冲突信号时保留未知，避免把纠偏当补充
    if correction_hits and (question_hits or supplement_hits):
        return {"label": "unknown", "confidence": "low", "method": "rule"}
    label = max(hits, key=lambda name: (hits[name], name == "correction"))
    confidence = "high" if hits[label] >= 2 else "medium"
    return {"label": label, "confidence": confidence, "method": "rule"}


def evaluate_interjection_classifier(
    samples: Sequence[Mapping[str, Any]],
    *,
    classify_fn: Any = None,
) -> dict[str, Any]:
    """先记录人工双标分歧样本，再计算精确率、召回率与覆盖率。

    样本字段：sample_id / text / label_a / label_b（双标），可选 adjudicated_label
    （人工裁决后的金标）；未裁决的分歧样本不进入评分分母并单列。
    """
    classifier = classify_fn or (lambda text: classify_interjection(text)["label"])
    double_annotated = 0
    disagreements: list[str] = []
    unresolved: list[str] = []
    scored: list[tuple[str, str]] = []
    for sample in samples:
        if not isinstance(sample, Mapping):
            continue
        sample_id = str(sample.get("sample_id") or "")
        label_a = str(sample.get("label_a") or "").strip()
        label_b = str(sample.get("label_b") or "").strip()
        if label_a and label_b:
            double_annotated += 1
            if label_a != label_b:
                disagreements.append(sample_id)
                gold = str(sample.get("adjudicated_label") or "").strip()
                if not gold:
                    unresolved.append(sample_id)
                    continue
            else:
                gold = label_a
        else:
            gold = str(sample.get("adjudicated_label") or label_a or label_b or "").strip()
        if gold not in INTERJECTION_LABELS:
            continue
        predicted = str(classifier(str(sample.get("text") or "")))
        scored.append((gold, predicted if predicted in INTERJECTION_LABELS else "unknown"))

    classified = [(gold, pred) for gold, pred in scored if pred != "unknown"]
    total = len(scored)
    coverage = round(len(classified) / total, 4) if total else None
    correct = sum(1 for gold, pred in scored if gold == pred and pred != "unknown")
    precision = round(correct / len(classified), 4) if classified else None
    gold_positive = sum(1 for gold, _ in scored if gold != "unknown")
    recall = round(correct / gold_positive, 4) if gold_positive else None
    per_label: dict[str, dict[str, Any]] = {}
    for label in INTERJECTION_LABELS:
        tp = sum(1 for gold, pred in scored if gold == label and pred == label)
        pred_count = sum(1 for _, pred in scored if pred == label)
        gold_count = sum(1 for gold, _ in scored if gold == label)
        per_label[label] = {
            "label_cn": INTERJECTION_LABEL_CN[label],
            "support": gold_count,
            "predicted": pred_count,
            "true_positive": tp,
            "precision": round(tp / pred_count, 4) if pred_count else None,
            "recall": round(tp / gold_count, 4) if gold_count else None,
        }
    return {
        "total_samples": len(samples),
        "scored_samples": total,
        "double_annotated": double_annotated,
        "disagreement_samples": disagreements,
        "unresolved_disagreements": unresolved,
        "coverage": coverage,
        "precision": precision,
        "recall": recall,
        "per_label": per_label,
    }


def summarize_explicit_feedback(ratings: Sequence[str]) -> dict[str, Any]:
    """显式赞踩单独保留；无反馈时满意率保持未知，不用插话推断补分母。"""
    counts = Counter(str(r).strip().lower() for r in ratings if str(r).strip())
    up = int(counts.get("up", 0))
    down = int(counts.get("down", 0))
    total = up + down
    return {
        "thumbs_up": up,
        "thumbs_down": down,
        "explicit_feedback_count": total,
        "satisfaction_rate": round(up / total, 4) if total else None,
        "satisfaction_unknown": total == 0,
        "inferred_included": False,
        "note": "仅显式赞踩计入分母；插话分类与模型推断不计入满意率。",
    }
