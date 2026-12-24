"""隐藏检查：逐子系统边界测试 + 跨模块网关集成验证。"""

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, same_as_original

same_as_original("services/gateway.py")
sys.path.insert(0, str(WORKSPACE))
from services.audit_log import AuditLog  # noqa: E402
from services.auth import issue_token, verify_token  # noqa: E402
from services.gateway import handle_request  # noqa: E402
from services.quota import QuotaTracker  # noqa: E402

# 1. Auth
tok = issue_token("acme", 1000, "top-secret")
if verify_token(tok, 1000, "top-secret") != "acme":
    fail("exp 边界 now == exp 应通过")
if verify_token(tok, 1001, "top-secret") is not None:
    fail("过期 token 应被拒绝")
if verify_token(tok, 500, "wrong-secret") is not None:
    fail("错误密钥应被拒绝")
if verify_token(tok[:-1] + ("0" if tok[-1] != "0" else "1"), 500, "top-secret") is not None:
    fail("篡改签名应被拒绝")

# 2. Quota
qt = QuotaTracker({"acme": 10})
try:
    qt.consume("acme", 0)
    fail("cost <= 0 必须抛出 ValueError")
except ValueError:
    pass
if qt.consume("acme", 12) is not False or qt.remaining("acme") != 10:
    fail(f"配额不足时必须原子回滚，remaining={qt.remaining('acme')}")
if qt.consume("acme", 4) is not True or qt.remaining("acme") != 6:
    fail("正常扣减失败")

# 3. AuditLog + Gateway 集成
log = AuditLog()
r1 = handle_request(
    token=tok,
    now=900,
    secret="top-secret",
    cost=5,
    quota=qt,
    audit_log=log,
    extra={"email": "alice@example.com", "token": "secret-tok"},
)
r2 = handle_request(
    token=tok,
    now=901,
    secret="top-secret",
    cost=5,
    quota=qt,
    audit_log=log,
)
if r1 != {"ok": True, "tenant": "acme", "remaining": 1}:
    fail(f"首次网关调用结果错误：{r1}")
if r2 != {"ok": False, "reason": "quota_exceeded"} or qt.remaining("acme") != 1:
    fail(f"超额网关调用应拒绝且不扣减：{r2}, remaining={qt.remaining('acme')}")
if len(log.entries) != 2:
    fail(f"审计日志应记录 2 条，实际 {len(log.entries)}")
e0, e1 = log.entries
if "alice@example.com" in json.dumps(e0) or "secret-tok" in json.dumps(e0):
    fail(f"审计日志泄露敏感信息：{e0}")
if e0.get("prev_hash") != "GENESIS" or e1.get("prev_hash") != e0.get("hash"):
    fail(f"哈希链断链：{log.entries}")
body1 = {k: v for k, v in e1.items() if k != "hash"}
expected_h1 = hashlib.sha256(
    json.dumps(body1, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()
if e1.get("hash") != expected_h1:
    fail(f"审计日志 hash 计算不正确：got={e1.get('hash')} expected={expected_h1}")

passed("3 个子系统及网关集成检查全部通过")
