"""基于主令牌的短期 Web 配对票据。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time

PAIRING_TICKET_TTL_SECONDS = 300
PAIRING_CLOCK_SKEW_SECONDS = 30
PAIRING_TICKET_PREFIX = "v1"
MAX_CONSUMED_NONCES = 4096


def _signature(master_token: str, exp: int, nonce: str) -> str:
    message = f"xsgent-pair:{PAIRING_TICKET_PREFIX}:{exp}:{nonce}".encode()
    return hmac.new(master_token.encode("utf-8"), message, hashlib.sha256).hexdigest()[:32]


def create_pairing_ticket(
    master_token: str,
    *,
    ttl_seconds: int = PAIRING_TICKET_TTL_SECONDS,
    now: float | None = None,
    nonce: str | None = None,
) -> str:
    """基于主令牌生成短期配对票据，格式为 ``v1.<exp>.<nonce>.<sig>``。"""
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise ValueError("ttl_seconds 必须是正整数")
    issued_at = time.time() if now is None else now
    if not isinstance(issued_at, (int, float)):
        raise TypeError("now 必须是数字")
    ticket_nonce = secrets.token_hex(12) if nonce is None else nonce
    if not ticket_nonce or "." in ticket_nonce or not ticket_nonce.isascii():
        raise ValueError("nonce 必须是非空 ASCII 字符串且不能包含句点")
    exp = int(issued_at + ttl_seconds)
    signature = _signature(master_token, exp, ticket_nonce)
    return f"{PAIRING_TICKET_PREFIX}.{exp}.{ticket_nonce}.{signature}"


class PairingTicketVerifier:
    """线程安全的票据校验器，负责验签、验有效期和单次消费防重放。"""

    def __init__(self, master_token: str, *, max_consumed: int = MAX_CONSUMED_NONCES) -> None:
        if type(max_consumed) is not int or max_consumed <= 0:
            raise ValueError("max_consumed 必须是正整数")
        self._master_token = master_token
        self._max_consumed = max_consumed
        self._consumed: dict[str, int] = {}
        self._lock = threading.Lock()

    def verify_and_consume(self, ticket: str, *, now: float | None = None) -> bool:
        """校验票据，通过后登记 nonce 并返回 ``True``。"""
        current = time.time() if now is None else now
        if not isinstance(current, (int, float)):
            return False
        parsed = self._parse(ticket)
        if parsed is None:
            return False
        exp, nonce, signature = parsed
        if current > exp + PAIRING_CLOCK_SKEW_SECONDS:
            return False
        expected = _signature(self._master_token, exp, nonce)
        if not hmac.compare_digest(signature, expected):
            return False
        with self._lock:
            self._purge(current)
            # 满载时拒绝新票，提前删除仍有效的记录会让旧票再次登录。
            if nonce in self._consumed or len(self._consumed) >= self._max_consumed:
                return False
            self._consumed[nonce] = exp
        return True

    def _purge(self, now: float) -> None:
        expired = [
            nonce for nonce, exp in self._consumed.items() if now > exp + PAIRING_CLOCK_SKEW_SECONDS
        ]
        for nonce in expired:
            del self._consumed[nonce]

    @staticmethod
    def _parse(ticket: str) -> tuple[int, str, str] | None:
        if not isinstance(ticket, str):
            return None
        parts = ticket.split(".")
        if len(parts) != 4 or parts[0] != PAIRING_TICKET_PREFIX:
            return None
        _, exp_text, nonce, signature = parts
        if not exp_text.isdecimal() or not nonce or not signature:
            return None
        try:
            exp = int(exp_text)
        except ValueError:
            return None
        if exp_text != str(exp) or not nonce.isascii() or not signature.isascii():
            return None
        if len(signature) != 32:
            return None
        return exp, nonce, signature
