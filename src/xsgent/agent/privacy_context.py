"""Bind an in-memory privacy scope to the real session, never to a global LLM."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from xsgent.privacy_proxy import (
    ACTIVE_PRIVACY_CONTEXT,
    ActivePrivacyContext,
    PrivacyPolicySnapshot,
    PrivacyScope,
)

if TYPE_CHECKING:
    from xsgent.agent.session import Session


@contextlib.contextmanager
def bind_session_privacy(
    session: Session,
    policy: PrivacyPolicySnapshot,
    *,
    call_site: str = "main_turn",
    event_sink: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[ActivePrivacyContext | None]:
    """Per-turn call capabilities, reused session-local alias key and provider partitions.

    Every branch gets its own scope. Only policy, not reverse mappings, is inherited.
    """
    if not policy.enabled:
        session._privacy_scope = None
        token = ACTIVE_PRIVACY_CONTEXT.set(None)
        try:
            yield None
        finally:
            ACTIVE_PRIVACY_CONTEXT.reset(token)
        return
    if session._privacy_scope is None:
        session._privacy_scope = PrivacyScope()

    def sink(event: dict[str, Any]) -> None:
        if not policy.keep_safe_stats:
            return
        projected = safe_privacy_event(event)
        if projected is None:
            return
        event = projected
        payload = {k: v for k, v in event.items() if k != "type"}
        if session.active_turn_id:
            payload["turn_id"] = session.active_turn_id
        # Safe producers only: no raw prompt, arguments or map in event shape.
        session.record_telemetry(str(event["type"]), payload)
        if event_sink is not None:
            event_sink({"type": event["type"], **payload})

    active = ActivePrivacyContext(
        policy=policy,
        scope=session._privacy_scope,
        session_id=session.id,
        call_site=call_site,
        event_sink=sink,
    )
    token = ACTIVE_PRIVACY_CONTEXT.set(active)
    try:
        yield active
    finally:
        ACTIVE_PRIVACY_CONTEXT.reset(token)


@contextlib.contextmanager
def isolate_inherited_privacy(session: Session, *, root: str) -> Iterator[None]:
    active = ACTIVE_PRIVACY_CONTEXT.get()
    if active is None or active.session_id == session.id:
        yield
        return
    policy = replace(
        active.policy, workspaces=tuple(dict.fromkeys((*active.policy.workspaces, root)))
    )
    with bind_session_privacy(session, policy, call_site="branch"):
        yield


def safe_privacy_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Explicit telemetry projection: no free text, raw commands, paths or mappings."""
    import math
    import re

    kinds = {
        "privacy/status",
        "privacy/request_checked",
        "privacy/request_sent",
        "privacy/request_blocked",
        "privacy/tool_restored",
        "privacy/tool_blocked",
        "privacy/scope_reset",
    }
    kind = event.get("type")
    if kind not in kinds:
        return None
    out: dict[str, Any] = {"type": kind}
    for name in ("enabled", "compiled_to_argv"):
        if isinstance(event.get(name), bool):
            out[name] = event[name]
    for name in (
        "scope_generation",
        "total_hits",
        "secret_hits",
        "project_hits",
        "restored_count",
        "previous_generation",
        "generation",
    ):
        value = event.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[name] = min(value, 2**31 - 1)
    elapsed = event.get("processing_ms")
    if (
        isinstance(elapsed, (int, float))
        and not isinstance(elapsed, bool)
        and math.isfinite(elapsed)
        and elapsed >= 0
    ):
        out["processing_ms"] = min(round(float(elapsed), 3), 2**31 - 1)
    for name in ("request_id", "attempt_id", "call_id", "turn_id"):
        value = event.get(name)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
            out[name] = value
    for name in ("reason_code", "outcome"):
        value = event.get(name)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z_]{1,64}", value):
            out[name] = value
    counts = event.get("counts")
    if isinstance(counts, dict):
        safe_categories = {
            "secret",
            "private_key",
            "jwt",
            "api_key_sk",
            "github_token",
            "slack_token",
            "google_api_key",
            "aws_access_key",
            "auth_header",
            "cookie_header",
            "bearer",
            "url_credential",
            "url_secret_query",
            "secret_kv",
            "secret_kv_numeric",
            "url",
            "host",
            "ssh_target",
            "email",
            "workspace",
            "home",
            "path",
            "username",
            "internal_host",
            "private_ip",
            "public_ip",
            "ipv6",
            "project",
            "custom_keyword",
            "custom_pattern",
            "overlap",
            "secret_field",
            "known_secret",
        }
        out["counts"] = {
            name: min(value, 2**31 - 1)
            for name, value in counts.items()
            if name in safe_categories
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
        }
    return out
