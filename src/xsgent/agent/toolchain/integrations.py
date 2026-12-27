"""开发工具链外围集成的领域模型与确定性解析/校验器（设计 0022 P2/P3）。

本模块保持纯函数与领域契约，不直接拼接 shell，也不在默认工具表暴露高风险写操作：
- **CI 失败归因（P2）**：``CiRunSummary`` + 敏感信息脱敏 + CI 原始日志降噪摘要；
- **Terraform 变更预览（P3）**：``PlanSummary`` + ``terraform show -json`` 只读解析，
  标出有状态/敏感资源的销毁或重建风险（绝不封装 ``apply`` / ``destroy``）；
- **Kubernetes 只读白名单（P3）**：``ResourceSummary`` + 只读动词/资源/命名空间白名单校验
  （严禁 ``secrets``、``apply``、``delete``、``exec``、``port-forward``）
  与 ``kubectl -o json`` 解析。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# P2: CI 失败归因（CiRunSummary）
# ---------------------------------------------------------------------------

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CI_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\s+"
)
_CI_ERROR_LINE_RE = re.compile(
    r"(?:^##\[error\]|\bERROR\b|\bFAILED\b|\bFAIL\b|\bAssertionError\b|"
    r"\bTraceback\b|\bException\b|\bpanic:|\berror\[E\d+\]|\bTS\d{4}:|exit code [1-9])",
    re.IGNORECASE,
)
_CI_NOISE_LINE_RE = re.compile(
    r"^(?:##\[group\]|##\[endgroup\]|Run\s+|shell:\s+|env:\s+|Downloading\s+|Installing\s+|"
    r"Using cached\s+|\s*$)",
    re.IGNORECASE,
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{12,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)\b(token|password|passwd|secret|api[_-]?key)\s*[:=]\s*['\"]?([^\s'\",;]{6,})"),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
)


class CiRunSummary(BaseModel):
    """CI 运行与失败归因摘要（领域模型，而非强塞进通用诊断结构）。"""

    provider: str = "github"
    run_id: str = ""
    workflow: str = ""
    status: str = "completed"
    conclusion: str = "failure"
    failed_jobs: list[str] = Field(default_factory=list)
    error_excerpts: list[str] = Field(default_factory=list)
    redacted_count: int = 0
    suggested_checks: list[str] = Field(default_factory=list)


def redact_secrets(text: str) -> tuple[str, int]:
    """对 CI 日志或配置片段中的常见凭据做确定性脱敏，返回 ``(脱敏文本, 命中次数)``。"""
    total = 0
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result, count = pattern.subn(replacement, result)
        total += count
    return result, total


def summarize_ci_failure_log(
    raw_log: str,
    *,
    provider: str = "github",
    run_id: str = "",
    workflow: str = "",
    failed_jobs: Sequence[str] | None = None,
    max_excerpts: int = 12,
) -> CiRunSummary:
    """对 CI 失败日志做去噪、脱敏与关键错误片段提取，并推荐本地 ``verify`` 复现项。"""
    cleaned_text, redacted_count = redact_secrets(_ANSI_ESCAPE_RE.sub("", raw_log))
    excerpts: list[str] = []
    seen: set[str] = set()
    for raw_line in cleaned_text.splitlines():
        line = _CI_TIMESTAMP_PREFIX_RE.sub("", raw_line).strip()
        if not line or _CI_NOISE_LINE_RE.match(line):
            continue
        if _CI_ERROR_LINE_RE.search(line):
            clipped = line[:240]
            if clipped not in seen:
                seen.add(clipped)
                excerpts.append(clipped)
            if len(excerpts) >= max_excerpts:
                break

    lowered = cleaned_text.lower()
    suggested: list[str] = []
    for marker, check in (
        ("pytest", "pytest"),
        ("ruff", "ruff"),
        ("pyright", "pyright"),
        ("eslint", "eslint"),
        ("tsc", "tsc"),
        ("go test", "go_test"),
        ("cargo test", "cargo_test"),
        ("clippy", "cargo_clippy"),
        ("ctest", "ctest"),
    ):
        if marker in lowered and check not in suggested:
            suggested.append(check)

    return CiRunSummary(
        provider=provider,
        run_id=run_id,
        workflow=workflow,
        status="completed",
        conclusion="failure" if excerpts or failed_jobs else "unknown",
        failed_jobs=list(failed_jobs or []),
        error_excerpts=excerpts,
        redacted_count=redacted_count,
        suggested_checks=suggested,
    )


# ---------------------------------------------------------------------------
# P3: Terraform 只读变更预览（PlanSummary）
# ---------------------------------------------------------------------------

_STATEFUL_OR_SENSITIVE_RESOURCE_TOKENS = (
    "db_",
    "_db",
    "rds",
    "sql",
    "database",
    "postgres",
    "mysql",
    "redis",
    "elasticache",
    "dynamodb",
    "s3_bucket",
    "storage_bucket",
    "volume",
    "disk",
    "ebs",
    "vpc",
    "subnet",
    "iam",
    "kms",
    "secret",
    "eks_cluster",
    "gke",
    "kubernetes_cluster",
)


class PlanResourceChange(BaseModel):
    """Terraform 单条资源变更摘要。"""

    address: str
    resource_type: str
    actions: list[str]
    risk_level: Literal["low", "medium", "high"] = "low"
    reason: str = ""


class PlanSummary(BaseModel):
    """Terraform ``plan -json``（``terraform show -json``）只读摘要。"""

    terraform_version: str = ""
    add: int = 0
    change: int = 0
    destroy: int = 0
    replace: int = 0
    no_op: int = 0
    high_risk_changes: list[PlanResourceChange] = Field(default_factory=list)
    changes: list[PlanResourceChange] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _is_stateful_or_sensitive(resource_type: str) -> bool:
    lowered = resource_type.lower()
    return any(token in lowered for token in _STATEFUL_OR_SENSITIVE_RESOURCE_TOKENS)


def parse_terraform_plan_json(raw_json: str) -> PlanSummary:
    """解析 ``terraform show -json <planfile>`` 输出，统计增删改重建并标出高风险项。"""
    text = raw_json.strip()
    if not text:
        raise ValueError("Terraform plan JSON 为空")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Terraform plan JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Terraform plan JSON 顶层必须是对象")

    tf_version = str(data.get("terraform_version") or "")
    raw_changes = data.get("resource_changes")
    if raw_changes is None:
        raw_changes = []
    if not isinstance(raw_changes, list):
        raise ValueError("Terraform plan JSON 缺少有效的 resource_changes 数组")

    add = change = destroy = replace = no_op = 0
    changes: list[PlanResourceChange] = []
    high_risk: list[PlanResourceChange] = []
    warnings: list[str] = []

    for entry in raw_changes:
        if not isinstance(entry, dict):
            continue
        address = str(entry.get("address") or "<unknown>")
        res_type = str(entry.get("type") or "")
        change_obj = entry.get("change")
        actions_raw = change_obj.get("actions") if isinstance(change_obj, dict) else None
        actions = [str(a) for a in actions_raw] if isinstance(actions_raw, list) else ["no-op"]
        action_set = set(actions)

        if action_set == {"no-op"} or action_set == {"read"}:
            no_op += 1
            continue

        is_replace = "delete" in action_set and "create" in action_set
        is_destroy = action_set == {"delete"}
        if is_replace:
            replace += 1
        elif is_destroy:
            destroy += 1
        elif "create" in action_set:
            add += 1
        elif "update" in action_set:
            change += 1

        risk: Literal["low", "medium", "high"] = "low"
        reason = ""
        if is_destroy or is_replace:
            if _is_stateful_or_sensitive(res_type):
                risk = "high"
                op = "重建（replace）" if is_replace else "销毁（destroy）"
                reason = f"有状态或关键基础设施资源 `{res_type}` 将被{op}，存在数据丢失或中断风险"
            else:
                risk = "medium"
                reason = "资源将被重建或销毁"
        item = PlanResourceChange(
            address=address,
            resource_type=res_type,
            actions=actions,
            risk_level=risk,
            reason=reason,
        )
        changes.append(item)
        if risk == "high":
            high_risk.append(item)

    if high_risk:
        warnings.append(
            f"检测到 {len(high_risk)} 处高风险销毁/重建变更，执行前请人工核对备份与回滚方案。"
        )
    return PlanSummary(
        terraform_version=tf_version,
        add=add,
        change=change,
        destroy=destroy,
        replace=replace,
        no_op=no_op,
        high_risk_changes=high_risk,
        changes=changes,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# P3: Kubernetes 只读白名单（ResourceSummary）
# ---------------------------------------------------------------------------

K8S_ALLOWED_VERBS: frozenset[str] = frozenset({"get", "describe", "logs"})
K8S_FORBIDDEN_VERBS: frozenset[str] = frozenset(
    {
        "apply",
        "delete",
        "exec",
        "port-forward",
        "patch",
        "edit",
        "replace",
        "scale",
        "cordon",
        "drain",
        "create",
        "cp",
        "attach",
        "run",
    }
)
K8S_ALLOWED_RESOURCES: frozenset[str] = frozenset(
    {
        "pod",
        "pods",
        "po",
        "deployment",
        "deployments",
        "deploy",
        "service",
        "services",
        "svc",
        "event",
        "events",
        "ev",
        "replicaset",
        "replicasets",
        "rs",
        "statefulset",
        "statefulsets",
        "sts",
        "job",
        "jobs",
        "cronjob",
        "cronjobs",
        "ingress",
        "ingresses",
        "ing",
        "configmap",
        "configmaps",
        "cm",
        "node",
        "nodes",
        "no",
    }
)
_K8S_SAFE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")


class ResourceSummary(BaseModel):
    """Kubernetes 只读资源摘要（剥离 env/secrets 等敏感字段）。"""

    kind: str
    name: str
    namespace: str = "default"
    status: str = "Unknown"
    ready: str = ""
    restarts: int = 0
    summary: str = ""


def validate_k8s_readonly_request(
    verb: str,
    resource: str | None = None,
    *,
    name: str | None = None,
    namespace: str = "default",
    allowed_namespaces: Sequence[str] | None = None,
    tail: int = 100,
    kubectl: str = "kubectl",
) -> list[str]:
    """校验 Kubernetes 只读白名单并构造固定 ``kubectl`` argv（绝不走 shell）。"""
    clean_verb = verb.strip().lower()
    if clean_verb in K8S_FORBIDDEN_VERBS or clean_verb not in K8S_ALLOWED_VERBS:
        raise ValueError(
            f"Kubernetes 只读白名单拒绝操作 `{verb}`；"
            f"仅允许：{', '.join(sorted(K8S_ALLOWED_VERBS))}"
        )

    clean_ns = namespace.strip()
    if not clean_ns or not _K8S_SAFE_NAME_RE.fullmatch(clean_ns):
        raise ValueError(f"非法的 Kubernetes namespace：{namespace!r}")
    if allowed_namespaces is not None and clean_ns not in set(allowed_namespaces):
        raise ValueError(
            f"namespace `{clean_ns}` 不在允许白名单内（允许：{', '.join(allowed_namespaces)}）"
        )

    if name is not None and not _K8S_SAFE_NAME_RE.fullmatch(name.strip()):
        raise ValueError(f"非法的 Kubernetes 资源名：{name!r}")

    if clean_verb == "logs":
        if not name:
            raise ValueError("kubectl logs 必须指定具体的 Pod 名称")
        bounded_tail = max(1, min(tail, 500))
        return [kubectl, "logs", "-n", clean_ns, f"--tail={bounded_tail}", name.strip()]

    clean_res = (resource or "").strip().lower()
    if clean_res in ("secret", "secrets"):
        raise ValueError("安全红线：禁止读取 Kubernetes Secret 资源")
    if clean_res not in K8S_ALLOWED_RESOURCES:
        raise ValueError(
            f"Kubernetes 资源 `{resource}` 不在只读白名单内"
        )

    argv = [kubectl, clean_verb, clean_res, "-n", clean_ns]
    if name:
        argv.append(name.strip())
    if clean_verb == "get":
        argv.extend(["-o", "json"])
    return argv


def _summarize_k8s_item(item: dict[str, Any]) -> ResourceSummary:
    kind = str(item.get("kind") or "Resource")
    raw_meta = item.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_status = item.get("status")
    status_obj: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    name = str(meta.get("name") or "<unknown>")
    namespace = str(meta.get("namespace") or "default")

    status = "Unknown"
    ready = ""
    restarts = 0
    summary = ""

    if kind == "Pod":
        status = str(status_obj.get("phase") or "Unknown")
        containers = status_obj.get("containerStatuses")
        if isinstance(containers, list):
            ready_count = sum(1 for c in containers if isinstance(c, dict) and c.get("ready"))
            restarts = sum(
                int(c.get("restartCount") or 0) for c in containers if isinstance(c, dict)
            )
            ready = f"{ready_count}/{len(containers)}"
            waiting_reasons = [
                str(c["state"]["waiting"].get("reason"))
                for c in containers
                if isinstance(c, dict)
                and isinstance(c.get("state"), dict)
                and isinstance(c["state"].get("waiting"), dict)
                and c["state"]["waiting"].get("reason")
            ]
            if waiting_reasons:
                status = waiting_reasons[0]
    elif kind == "Deployment":
        raw_spec = item.get("spec")
        spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
        desired = int(spec.get("replicas") or 0)
        ready_replicas = int(status_obj.get("readyReplicas") or 0)
        ready = f"{ready_replicas}/{desired}"
        status = "Available" if ready_replicas >= desired else "Degraded"
    elif kind == "Event":
        status = str(item.get("type") or "Normal")
        reason = str(item.get("reason") or "")
        message = str(item.get("message") or "")
        summary = f"{reason}: {message}".strip(": ")[:200]
    else:
        status = str(status_obj.get("phase") or "Active")

    return ResourceSummary(
        kind=kind,
        name=name,
        namespace=namespace,
        status=status,
        ready=ready,
        restarts=restarts,
        summary=summary,
    )


def parse_k8s_resource_json(raw_json: str) -> list[ResourceSummary]:
    """解析 ``kubectl get -o json`` 输出为脱敏的 ``ResourceSummary`` 列表。"""
    text = raw_json.strip()
    if not text:
        raise ValueError("kubectl JSON 输出为空")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"kubectl JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("kubectl JSON 顶层必须是对象")
    if data.get("kind") == "List" and isinstance(data.get("items"), list):
        return [_summarize_k8s_item(item) for item in data["items"] if isinstance(item, dict)]
    return [_summarize_k8s_item(data)]
