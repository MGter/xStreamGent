"""Assemble a frozen privacy policy from the existing settings and project inventory."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.app.audit.redact import RedactConfigError, load_redact_rules_config, validate_safe_regex
from xsgent.app.preferences import load_known_workspaces
from xsgent.config import Settings
from xsgent.privacy_proxy import PrivacyPolicySnapshot, PrivacyProxyError
from xsgent.redact_engine import CustomRegexRule, CustomTermRule, project_title_from_workspace

if TYPE_CHECKING:
    from xsgent.agent.session import Session


def privacy_policy_for_session(
    settings: Settings, session: Session, *, roots: tuple[str, ...] = ()
) -> PrivacyPolicySnapshot:
    cfg = settings.privacy_proxy
    if not cfg.enabled:
        return PrivacyPolicySnapshot()
    # Include configured additional writable directories for every model call
    # (main turn, manual compaction and suggestions), not just the main root.
    extra_roots = tuple(str(p) for p in settings.additional_dirs)
    all_roots = tuple(dict.fromkeys((*roots, *extra_roots)))
    workspaces = {root for root in (session.cwd, *all_roots) if root}
    titles = {project_title_from_workspace(session.cwd, session.remote)}
    # Existing inventory, no additional project database or raw mapping store.
    if cfg.mask_project_titles:
        for entry in load_known_workspaces():
            titles.add(
                project_title_from_workspace(
                    entry.get("place") or entry.get("workspace"), entry.get("remote")
                )
            )
        titles.update(project_title_from_workspace(root) for root in all_roots)
    try:
        rules = load_redact_rules_config(strict_fail=True)
        terms = (
            tuple(
                CustomTermRule(
                    term=rule.term,
                    rule_id=rule.id,
                    case_sensitive=rule.case_sensitive,
                    word_boundary=rule.word_boundary,
                    enabled=rule.enabled,
                )
                for rule in rules.keywords
            )
            if cfg.mask_custom_terms
            else ()
        )
        regexes = (
            tuple(
                CustomRegexRule(pattern=validate_safe_regex(pattern), kind="custom_pattern")
                for pattern in rules.legacy_regex_patterns
            )
            if cfg.mask_custom_terms
            else ()
        )
    except RedactConfigError:
        raise PrivacyProxyError(
            "隐私规则不可用，请修正规则后重试；未发送模型请求。", code="PRIVACY_SCAN_FAILED"
        ) from None
    return PrivacyPolicySnapshot(
        enabled=True,
        profile=cfg.profile,
        mask_secrets=True,
        mask_project_titles=cfg.mask_project_titles,
        mask_workspaces=cfg.mask_workspaces,
        mask_paths=cfg.mask_paths,
        mask_emails=cfg.mask_emails,
        mask_urls=cfg.mask_urls,
        mask_hosts=cfg.mask_hosts,
        mask_ips=cfg.mask_ips,
        mask_private_ipv4=cfg.mask_private_ipv4,
        mask_private_ipv6=cfg.mask_private_ipv6,
        mask_link_local=cfg.mask_link_local,
        mask_cgnat=cfg.mask_cgnat,
        mask_macs=cfg.mask_macs,
        mask_ssh_identities=cfg.mask_ssh_identities,
        mask_labeled_pii=cfg.mask_labeled_pii,
        preserve_url_structure=cfg.preserve_url_structure,
        mask_custom_terms=cfg.mask_custom_terms,
        providers=tuple(cfg.providers),
        workspaces=tuple(sorted(workspaces)),
        project_titles=tuple(sorted(t for t in titles if t)),
        home_dir=str(Path.home()),
        custom_terms=terms,
        custom_regexes=regexes,
        keep_safe_stats=cfg.keep_safe_stats,
        rehydrate_display_stream=cfg.rehydrate_display_stream,
        config_revision=rules.revision,
    )


async def privacy_policy_for_session_async(
    settings: Settings, session: Session, *, roots: tuple[str, ...] = ()
) -> PrivacyPolicySnapshot:
    """Keep rule-file reads and locks off the event loop; disabled path is a no-op."""
    if not settings.privacy_proxy.enabled:
        return PrivacyPolicySnapshot()
    return await asyncio.to_thread(privacy_policy_for_session, settings, session, roots=roots)
