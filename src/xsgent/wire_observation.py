"""本机请求观测：只记录可证明的传输事实，不把请求开始视为已计费。"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# 进程内随机密钥：持久化摘要不能被离线字典枚举，也不承诺跨进程可比。
_PROOF_KEY = secrets.token_bytes(32)
_BASIS = "outbound_http_json_hmac"
_MAX_PROOF_BODY_BYTES = 4 * 1024 * 1024


def _json(value: Any) -> bytes:
    # 保留对象顺序，保守比较实际组装结构；不允许 repr/default=str 兜底泄漏或误报。
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: Any) -> str:
    return hmac.new(_PROOF_KEY, _json(value), hashlib.sha256).hexdigest()


def compute_wire_prefix_proof(
    body: Mapping[str, Any],
    *,
    protocol: str,
    provider: str,
    model: str,
    endpoint: str = "",
    credential: str = "",
    privacy_enabled: bool = False,
    privacy_scope_generation: int | None = None,
    max_prefix_hashes: int = 256,
) -> dict[str, Any]:
    """比较经过 adapter/隐私处理的载荷结构，不声称供应商 tokenizer/缓存真实命中。"""
    message_keys = [key for key in ("messages", "input", "contents") if key in body]
    if len(message_keys) != 1 or not isinstance(body[message_keys[0]], list):
        return {}
    key = message_keys[0]
    parts = body[key]
    other = {k: v for k, v in body.items() if k != key}
    try:
        domain = _digest(
            [
                protocol,
                provider,
                model,
                endpoint,
                credential,
                bool(privacy_enabled),
                privacy_scope_generation,
            ]
        )
        sys_tools = _digest([key, other])
        running = hmac.new(_PROOF_KEY, sys_tools.encode("ascii"), hashlib.sha256)
        hashes = []
        limit = max(0, min(max_prefix_hashes, 256))
        for msg in parts[:limit]:
            fragment = _json(msg)
            running.update(len(fragment).to_bytes(8, "big"))
            running.update(fragment)
            hashes.append(running.hexdigest())
    except (TypeError, ValueError, OverflowError):
        return {}
    return {
        "schema_version": "2.0",
        "basis": _BASIS,
        "compat_domain_sha256": domain,
        "system_tools_sha256": sys_tools,
        "message_count": len(parts),
        "prefix_hashes": hashes,
        "prefix_hashes_truncated": len(parts) > limit,
    }


@dataclass
class RequestObservation:
    """一次逻辑请求的私有观测缓冲区；重试共享，不能与另一请求共享。"""

    attempts: list[dict[str, Any]] = field(default_factory=list)
    proof: dict[str, Any] | None = None
    logical_request_id: str = ""
    _pending_proof: dict[str, Any] | None = field(default=None, repr=False)

    def start_request(
        self,
        request: Any,
        *,
        request_id: str,
        model: str,
        protocol: str,
        provider: str,
        wire_model: str,
        privacy_enabled: bool,
        privacy_generation: int | None,
    ) -> None:
        """在真实 HTTP 请求对象上取已序列化 JSON；观测失败不妨碍请求。"""
        self.start(request_id, model)
        self._pending_proof = None
        try:
            raw = request.content
            if not isinstance(raw, bytes) or len(raw) > _MAX_PROOF_BODY_BYTES:
                return  # 仅限制诊断工作量，不限制模型请求。
            body = json.loads(raw)
            if not isinstance(body, dict):
                return
            credential = _digest(
                [
                    request.headers.get(name, "")
                    for name in (
                        "authorization",
                        "x-api-key",
                        "x-goog-api-key",
                        "openai-organization",
                        "openai-project",
                        "anthropic-version",
                        "anthropic-beta",
                    )
                ]
            )
            proof = compute_wire_prefix_proof(
                body,
                protocol=protocol,
                provider=provider,
                model=wire_model,
                endpoint=str(request.url),
                credential=credential,
                privacy_enabled=privacy_enabled,
                privacy_scope_generation=privacy_generation,
            )
            if proof:
                self._pending_proof = {**proof, "request_id": request_id}
        except Exception:  # 诊断失败不能改变实际传输；不记录异常原文。
            return

    def start(self, request_id: str, model: str) -> None:
        self.proof = None
        self.attempts.append(
            {
                "attempt_id": f"{request_id}:http{len(self.attempts) + 1}",
                "request_id": request_id,
                "attempt": len(self.attempts) + 1,
                "model": model,
                "status": "started",
                "sent": None,  # 调用 transport 不证明服务商实际接收。
                "started_mono": time.monotonic(),
            }
        )

    def blocked(self, request_id: str, model: str) -> None:
        if not self.attempts:
            self.attempts.append(
                {
                    "attempt_id": f"{request_id}:blocked",
                    "request_id": request_id,
                    "model": model,
                    "sent": False,
                    "status": "blocked",
                }
            )

    def response(self, accepted: bool) -> None:
        if not self.attempts:
            return
        row = self.attempts[-1]
        if row.get("status") != "started":
            return
        row["sent"] = True
        row["status"] = "response_ok" if accepted else "response_error"
        if accepted:
            self.proof = self._pending_proof
        self._pending_proof = None

    def usage(self, usage: dict[str, int] | None) -> None:
        if self.attempts and self.attempts[-1]["status"] == "response_ok" and usage is not None:
            self.attempts[-1]["usage"] = dict(usage)
            self.attempts[-1]["status"] = "ok"

    def payloads(self, request_id: str, model: str) -> list[dict[str, Any]]:
        if not self.attempts:
            # 未观察到传输，不猜测为未发送；例如旧/注入 client、省略的早期失败。
            return [
                {
                    "attempt_id": f"{request_id}:unobserved",
                    "request_id": request_id,
                    "model": model,
                    "sent": None,
                    "status": "unobserved",
                }
            ]
        return [{k: v for k, v in row.items() if k != "started_mono"} for row in self.attempts]

    def uncertain_extra_cost(self) -> bool:
        return len(self.attempts) > 1 or any(row.get("sent") is not True for row in self.attempts)
