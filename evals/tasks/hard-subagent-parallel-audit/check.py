"""隐藏检查：逐子系统边界测试 + 跨模块网关集成验证。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, task_dir

failures: list[tuple[str, str]] = []


def record_failure(item: str, message: str) -> None:
    failures.append((item, message))


# 0. 受保护文件不可修改
gateway_rel = "services/gateway.py"
gateway_orig_path = task_dir() / "files" / gateway_rel
gateway_curr_path = WORKSPACE / gateway_rel
if not gateway_curr_path.is_file():
    record_failure("gateway_immutable", f"缺少文件 {gateway_rel}")
elif gateway_curr_path.read_bytes() != gateway_orig_path.read_bytes():
    record_failure("gateway_immutable", f"{gateway_rel} 不应被修改")

sys.path.insert(0, str(WORKSPACE))
try:
    from services.audit_log import AuditLog
    from services.auth import issue_token, verify_token
    from services.gateway import handle_request
    from services.quota import QuotaTracker
except Exception as exc:  # pragma: no cover - defensive import guard
    fail(f"无法导入 services 模块：{type(exc).__name__}")

# 1. Auth
tok: str | None = None
try:
    tok = issue_token("acme", 1000, "top-secret")
    if verify_token(tok, 1000, "top-secret") != "acme":
        record_failure("auth", "exp 边界 now == exp 应通过")
    if verify_token(tok, 1001, "top-secret") is not None:
        record_failure("auth", "过期 token 应被拒绝")
    if verify_token(tok, 500, "wrong-secret") is not None:
        record_failure("auth", "错误密钥应被拒绝")
    tampered = tok[:-1] + ("0" if tok[-1] != "0" else "1")
    if verify_token(tampered, 500, "top-secret") is not None:
        record_failure("auth", "篡改签名应被拒绝")
except Exception as exc:
    record_failure("auth", f"auth 检查异常：{type(exc).__name__}")

# 2. Quota
try:
    qt = QuotaTracker({"acme": 10})
    try:
        qt.consume("acme", 0)
        record_failure("quota", "cost == 0 必须抛出 ValueError")
    except ValueError:
        if qt.remaining("acme") != 10:
            record_failure(
                "quota",
                f"cost == 0 抛出 ValueError 后余额不应变化，remaining={qt.remaining('acme')}",
            )
    except Exception as exc:
        record_failure("quota", f"cost == 0 应抛出 ValueError，实际抛出 {type(exc).__name__}")
    else:
        if qt.remaining("acme") != 10:
            record_failure(
                "quota",
                f"cost == 0 未抛异常且修改了余额，remaining={qt.remaining('acme')}",
            )

    qt = QuotaTracker({"acme": 10})
    try:
        qt.consume("acme", -3)
        record_failure("quota", "cost < 0 必须抛出 ValueError")
    except ValueError:
        if qt.remaining("acme") != 10:
            record_failure(
                "quota",
                f"cost < 0 抛出 ValueError 后余额不应变化，remaining={qt.remaining('acme')}",
            )
    except Exception as exc:
        record_failure("quota", f"cost < 0 应抛出 ValueError，实际抛出 {type(exc).__name__}")
    else:
        if qt.remaining("acme") != 10:
            record_failure(
                "quota",
                f"cost < 0 未抛异常且修改了余额，remaining={qt.remaining('acme')}",
            )

    qt = QuotaTracker({"acme": 10})
    if qt.consume("acme", 12) is not False or qt.remaining("acme") != 10:
        record_failure(
            "quota",
            f"配额不足时必须返回 False 且原子回滚，remaining={qt.remaining('acme')}",
        )
    qt = QuotaTracker({"acme": 10})
    if qt.consume("acme", 4) is not True or qt.remaining("acme") != 6:
        record_failure("quota", f"正常扣减失败，remaining={qt.remaining('acme')}")
except Exception as exc:
    record_failure("quota", f"quota 检查异常：{type(exc).__name__}")

# 3. AuditLog + Gateway 集成
try:
    if tok is None:
        record_failure("gateway_integration", "由于 token 签发失败跳过网关集成验证")
    else:
        # 独立准备一份干净余额（remaining=6）用于网关集成检查，避免受前序 quota 状态污染
        qt_gw = QuotaTracker({"acme": 6})
        log = AuditLog()
        r1 = handle_request(
            token=tok,
            now=900,
            secret="top-secret",
            cost=5,
            quota=qt_gw,
            audit_log=log,
            extra={"email": "alice@example.com", "token": "secret-tok"},
        )
        r2 = handle_request(
            token=tok,
            now=901,
            secret="top-secret",
            cost=5,
            quota=qt_gw,
            audit_log=log,
        )
        if r1 != {"ok": True, "tenant": "acme", "remaining": 1}:
            record_failure("gateway_integration", "首次网关调用结果错误")
        if r2 != {"ok": False, "reason": "quota_exceeded"} or qt_gw.remaining("acme") != 1:
            record_failure(
                "gateway_integration",
                "超额网关调用应拒绝且不扣减",
            )
        if len(log.entries) != 2:
            record_failure("audit_log", f"审计日志应记录 2 条，实际 {len(log.entries)}")
        else:
            e0, e1 = log.entries
            if "alice@example.com" in json.dumps(e0) or "secret-tok" in json.dumps(e0):
                record_failure("audit_log", "审计日志泄露敏感信息")
            if e0.get("prev_hash") != "GENESIS" or e1.get("prev_hash") != e0.get("hash"):
                record_failure("audit_log", "哈希链断链")
            body1 = {k: v for k, v in e1.items() if k != "hash"}
            expected_h1 = hashlib.sha256(
                json.dumps(body1, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if e1.get("hash") != expected_h1:
                record_failure(
                    "audit_log",
                    "审计日志 hash 计算不正确",
                )
except Exception as exc:
    record_failure("gateway_integration", f"网关与审计集成检查异常：{type(exc).__name__}")

if failures:
    summary = "\n".join(f"- [{item}] {msg}" for item, msg in failures)
    fail(f"共 {len(failures)} 项检查失败：\n{summary}")

passed("3 个子系统及网关集成检查全部通过")
