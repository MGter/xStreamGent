"""Closed redaction categories for telemetry and safe Web previews.

Scanner kinds and historical aliases converge here at projection boundaries.
A scanner/rule-supplied string is never forwarded as a category label verbatim
unless it belongs to this fixed vocabulary.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

SECRET_REDACTION_CATEGORIES = frozenset(
    {
        "secret",
        "private_key",
        "jwt",
        "api_key_sk",
        "github_token",
        "slack_token",
        "google_api_key",
        "aws_key",
        "auth_header",
        "cookie_header",
        "bearer",
        "url_credential",
        "url_secret_query",
        "secret_kv",
        "webhook_url",
        "gitlab_token",
        "hf_token",
        "npm_token",
        "pypi_token",
        "tailscale_key",
        "stripe_key",
    }
)

SAFE_REDACTION_CATEGORIES = SECRET_REDACTION_CATEGORIES | {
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
    "ip",  # Legacy generic IP category, with no private/public distinction.
    "project",
    "custom_keyword",
    "custom_pattern",
    "pii",
    "overlap",
}

LEGACY_CATEGORY_ALIASES = {
    "aws_access_key": "aws_key",
    "secret_kv_numeric": "secret_kv",
    "url_secret": "url_secret_query",
    "secret_field": "secret",
    "known_secret": "secret",
    "custom_term": "custom_keyword",
    "custom_regex": "custom_pattern",
    "home_user": "username",
    "unc_path": "path",
    "ipv4": "ip",
    "ip_cidr": "ip",
    "ssh_fingerprint": "ssh_target",
    "ssh_public_key": "ssh_target",
    "mac": "host",
    "phone": "pii",
    "address": "pii",
    "id_card": "pii",
    "passport": "pii",
    "bearer_token": "bearer",
    "cookie": "cookie_header",
    "url_password": "url_credential",
}

MAX_REDACTION_COUNT = 2**31 - 1


def canonical_redaction_category(kind: object) -> str | None:
    if not isinstance(kind, str):
        return None
    if kind in SAFE_REDACTION_CATEGORIES:
        return kind
    if re.fullmatch(r"custom_regex_[0-9]+", kind):
        # Audit previews used a separate kind per configured regex. Folding
        # the numeric index prevents rule-level detail entering UI metadata.
        return "custom_pattern"
    return LEGACY_CATEGORY_ALIASES.get(kind)


def project_redaction_counts(counts: Mapping[str, object]) -> dict[str, int]:
    """Aggregate aliases and clamp numbers; ignore unrecognized raw keys."""
    safe: dict[str, int] = {}
    for kind, value in counts.items():
        category = canonical_redaction_category(kind)
        if category is None or not isinstance(value, int) or isinstance(value, bool) or value < 0:
            continue
        safe[category] = min(safe.get(category, 0) + value, MAX_REDACTION_COUNT)
    return safe
