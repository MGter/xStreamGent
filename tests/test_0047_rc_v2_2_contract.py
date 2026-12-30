"""0047-RC v2.2 FINAL 验收契约测试（RC-A / RC-B / RC-C / RC-D + Web 实验性标识）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from xsgent.agent.privacy_execution import PrivacyExecution, PrivacyExecutionError
from xsgent.llm import ToolCall
from xsgent.privacy_alias import (
    ALIAS_EXACT_RE,
    CANONICAL_ALIAS_PREFIXES,
    LEGACY_ALIAS_PREFIXES,
    MAX_ALIAS_TOKEN_LEN,
    parse_alias_kind,
)
from xsgent.privacy_identity import (
    load_or_create_local_user_identity,
)
from xsgent.privacy_proxy import (
    PrivacyPolicySnapshot,
    PrivacyScope,
    StreamRehydrator,
    _CachedSegment,
    _SegmentCache,
    transform_outbound_request,
)
from xsgent.redact_engine import (
    CustomTermRule,
    RedactionError,
    RedactionPolicySnapshot,
    RedactionScope,
    classify_mac_address,
    redact,
)

# ---------- RC-A: L1 凭据、Webhook、生态 Token 与标签 PII ----------


def test_rc_a_url_relative_uri_and_escaped_newline_boundaries() -> None:
    for profile in ("standard", "strict"):
        policy = RedactionPolicySnapshot(profile=profile)  # type: ignore[arg-type]
        scope = RedactionScope()
        sample = (
            r"GEThttps://api.example.invalid/v1/items?token=secret_tok_99\nnext_field=safe_val "
            r"rel=/v1/jobs?api_key=rel_secret_88&page=2 "
            r"kv_token=abc_secret_77\nkeep_me=ok"
        )
        res = redact(sample, policy_snapshot=policy, scope=scope)
        for leaked in ("secret_tok_99", "rel_secret_88", "abc_secret_77"):
            assert leaked not in res.text, f"profile={profile} leaked {leaked}"
        assert r"\nnext_field=safe_val" in res.text
        assert r"\nkeep_me=ok" in res.text
        assert "<REDACTED:url_secret>" in res.text


def test_rc_a_webhook_urls_and_ecosystem_tokens_in_standard_and_strict() -> None:
    samples = {
        "webhook_url": [
            "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXX",
            "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwxyz123456",
            "https://oapi.dingtalk.com/robot/send?access_token=dingsecret1234567890",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-secret-12345678",
            "https://open.feishu.cn/open-apis/bot/v2/hook/11111111-2222-3333-4444-555555555555",
        ],
        "gitlab_token": ["glpat-" + "A" * 24],
        "hf_token": ["hf_" + "B" * 24],
        "npm_token": ["npm_" + "C" * 24],
        "pypi_token": ["pypi-AgEI" + "D" * 24],
        "tailscale_key": ["tskey-auth-" + "E" * 16],
        "stripe_key": ["sk_live_" + "F" * 20],
    }
    for profile in ("standard", "strict"):
        policy = RedactionPolicySnapshot(profile=profile)  # type: ignore[arg-type]
        for expected_kind, values in samples.items():
            for raw in values:
                res = redact(f"val={raw}", policy_snapshot=policy, scope=RedactionScope())
                assert raw not in res.text
                assert f"<REDACTED:{expected_kind}>" in res.text


def test_rc_a_semantic_l1_tags_and_labeled_pii_without_false_positives() -> None:
    policy = RedactionPolicySnapshot(profile="standard", mask_labeled_pii=True)
    text = (
        "Authorization: Bearer syntheticBearerToken9999\n"
        "Cookie: sid=synthetic_cookie_val\n"
        "https://alice:syntheticUrlPass@example.invalid/repo\n"
        "phone: +1-555-019-2834\n"
        "住址：北京市朝阳区示例路 88 号\n"
        "id_card: 110101199001011234\n"
        "passport: E12345678\n"
        "safe_ts=1735567890 PTS=90000 DTS=89999 ver=v2.14.3 "
        "sha=9e8c3fe1234567890abcdef1234567890abcdef0 "
        "uuid=550e8400-e29b-41d4-a716-446655440000"
    )
    res = redact(text, policy_snapshot=policy, scope=RedactionScope())
    for secret in (
        "syntheticBearerToken9999",
        "synthetic_cookie_val",
        "syntheticUrlPass",
        "555-019-2834",
        "示例路 88 号",
        "110101199001011234",
        "E12345678",
    ):
        assert secret not in res.text
    for tag in (
        "<REDACTED:bearer_token>",
        "<REDACTED:cookie>",
        "<REDACTED:url_password>",
        "<REDACTED:phone>",
        "<REDACTED:address>",
        "<REDACTED:id_card>",
        "<REDACTED:passport>",
    ):
        assert tag in res.text
    # 零裸数字/时间戳/PTS/DTS/版本/Git SHA/UUID 误伤
    for safe in (
        "1735567890",
        "PTS=90000",
        "DTS=89999",
        "v2.14.3",
        "9e8c3fe1234567890abcdef1234567890abcdef0",
        "550e8400-e29b-41d4-a716-446655440000",
    ):
        assert safe in res.text


# ---------- RC-B: 本机 OS 用户持久密钥、Principal 隔离、三权分离与统一注册表 ----------


def test_rc_b03_cross_session_model_same_alias_with_isolated_receiver_grants(
    tmp_path: Path,
) -> None:
    home = tmp_path / "xsg-home"
    home.mkdir(mode=0o700)
    identity = load_or_create_local_user_identity(home)

    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/srv/demo/Orchid",))
    msg = [{"role": "user", "content": "open /srv/demo/Orchid/main.py"}]

    # Session 1 -> Model A & Model B；Session 2（模拟重启/Fork）-> Model C
    s1 = PrivacyScope(identity=identity)
    r_a = s1.partition("openai", "https://a.invalid", "cred-a", "openai-chat", session_id="s1")
    r_b = s1.partition("anthropic", "https://b.invalid", "cred-b", "anthropic", session_id="s1")
    s2 = PrivacyScope(identity=load_or_create_local_user_identity(home))
    r_c = s2.partition("gemini", "https://c.invalid", "cred-c", "gemini", session_id="s2")

    v_a = transform_outbound_request(msg, None, policy=policy, scope=r_a, protocol="openai-chat")
    v_b = transform_outbound_request(msg, None, policy=policy, scope=r_b, protocol="anthropic")
    v_c = transform_outbound_request(msg, None, policy=policy, scope=r_c, protocol="gemini")

    alias_a = next(iter(v_a.issued_aliases))
    assert alias_a.startswith("{{WORKSPACE_")
    assert v_b.issued_aliases == {alias_a}
    assert v_c.issued_aliases == {alias_a}

    # ReceiverGrant 隔离：仅 r_a 确认签发，r_b 不得继承 confirmed_aliases
    r_a.confirm_issued(v_a.issued_aliases, v_a.scope_generation)
    history = [{"role": "assistant", "content": f"found {alias_a}"}]
    assert transform_outbound_request(history, None, policy=policy, scope=r_a).issued_aliases == {
        alias_a
    }
    assert not transform_outbound_request(history, None, policy=policy, scope=r_b).issued_aliases


def test_rc_b04_canonical_entity_equivalence_vs_true_collision() -> None:
    scope = RedactionScope(key=b"C" * 32)
    policy = RedactionPolicySnapshot(profile="strict", mask_macs=True, mask_ips=True)

    # 等价格式（冒号/连字符 MAC、IPv6 压缩/展开、HOST 大小写）共享同一短码不报假碰撞
    res = redact(
        "m1=aa:bb:cc:dd:ee:ff m2=AA-BB-CC-DD-EE-FF "
        "v1=fe80:0000::1 v2=fe80::1 h1=App.Internal h2=app.internal",
        policy_snapshot=policy,
        scope=scope,
    )
    macs = re.findall(r"\{\{MAC_[a-z2-7]{12}\}\}", res.text)
    v6s = re.findall(r"\{\{IPV6_[a-z2-7]{12}\}\}", res.text)
    hosts = re.findall(r"\{\{HOST_[a-z2-7]{12}\}\}", res.text)
    assert len(macs) == 2 and macs[0] == macs[1]
    assert len(v6s) == 2 and v6s[0] == v6s[1]
    assert len(hosts) == 2 and hosts[0] == hosts[1]

    # 真正碰撞（不同规范实体被迫映射到同一短码）必须 fail-closed
    forced = RedactionScope(key=b"Z" * 32)
    forced._derive_code = lambda _cat, _val: "aaaaaaaaaaaa"  # type: ignore[method-assign]
    forced.alias_for("HOST", "alpha.internal", canonical_value="alpha.internal")
    with pytest.raises(RedactionError) as exc_info:
        forced.alias_for("HOST", "beta.internal", canonical_value="beta.internal")
    assert exc_info.value.code == "PRIVACY_SCOPE_INVALID"


def test_rc_b05_unified_prefix_registry_and_stream_rehydrator_long_prefix() -> None:
    for prefix in (*CANONICAL_ALIAS_PREFIXES, *LEGACY_ALIAS_PREFIXES):
        tok = f"{{{{{prefix}_abcdefghijkl}}}}"
        assert ALIAS_EXACT_RE.fullmatch(tok) is not None
        assert parse_alias_kind(tok) == prefix
        assert len(tok) <= MAX_ALIAS_TOKEN_LEN
    assert parse_alias_kind("{{Project_abcdefghijkl}}") == "PROJECT"
    assert parse_alias_kind("Project_abcdefghijkl") == "PROJECT"
    assert parse_alias_kind("{{UNKNOWN_abcdefghijkl}}") is None

    # StreamRehydrator 按最长多段前缀 SSH_FINGERPRINT 跨 3 字节切分也能精准还原
    scope = PrivacyScope(key=b"L" * 32)
    fp = "abcdef1234567890abcdef1234567890abcdef12345"
    policy = PrivacyPolicySnapshot(enabled=True, mask_ssh_identities=True)
    view = transform_outbound_request(
        [{"role": "user", "content": f"SHA256:{fp}"}],
        None,
        policy=policy,
        scope=scope,
    )
    fp_alias = next(a for a in view.issued_aliases if a.startswith("{{SSH_FINGERPRINT_"))
    rehydrator = StreamRehydrator(
        scope,
        expected_generation=view.scope_generation,
        issued_aliases=view.issued_aliases,
    )
    stream_text = f"key=SHA256:{fp_alias} done"
    out = "".join(rehydrator.feed(stream_text[i : i + 3]) for i in range(0, len(stream_text), 3))
    out += rehydrator.flush()
    assert out == f"key=SHA256:{fp} done"

    # 执行层对未签发旧前缀别名仍 fail-closed
    with pytest.raises(PrivacyExecutionError) as exc_info:
        PrivacyExecution.prepare(
            ToolCall(
                id="c1",
                name="read_file",
                arguments=json.dumps({"path": "{{WS_aaaaaaaaaaaa}}/a"}),
            ),
            policy=policy,
            scope=scope,
            issued_aliases=view.issued_aliases,
            expected_generation=view.scope_generation,
        )
    assert exc_info.value.code == "PRIVACY_ALIAS_UNRESOLVED"


# ---------- RC-C: IP / MAC / SSH / URL 骨架保留与细粒度开关 ----------


def test_rc_c_ip_granular_switches_skeletons_and_mac_ssh_defaults() -> None:
    # 1. 零静默放松：mask_private_ipv4=None 在 mask_ips=True 时默认脱敏 RFC1918
    p_default = PrivacyPolicySnapshot(enabled=True, profile="strict").to_redaction_policy()
    assert p_default.mask_macs is True
    assert p_default.mask_ssh_identities is True
    r_def = redact(
        "net=10.20.30.40/24 pkt=10.20.30.40.12345 mapped=::ffff:192.168.1.5 "
        "v6=fe80::1%eth0 ssh=alice@10.20.30.40:2222 "
        "pub=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyBlob123456789012345678901234 "
        "url=https://internal-ci.example.invalid:8443/v2/jobs?page=2 "
        "mac_mcast=01:00:5e:00:00:01 mac_lldp=01:80:c2:00:00:00",
        policy_snapshot=p_default,
        scope=RedactionScope(),
    )
    assert "/24" in r_def.text
    assert ".12345" in r_def.text
    assert "%eth0" in r_def.text
    assert ":2222" in r_def.text
    assert "ssh-ed25519 {{SSH_PUBKEY_" in r_def.text
    assert "https://{{HOST_" in r_def.text and ":8443/v2/jobs?page=2" in r_def.text
    assert "10.20.30.40" not in r_def.text
    assert "192.168.1.5" not in r_def.text
    # 01:80:c2:* 保留，但 01:00:5e:* 不做泛化放行（仍脱敏为 MAC）
    assert "01:80:c2:00:00:00" in r_def.text
    assert "01:00:5e:00:00:01" not in r_def.text
    assert "{{MAC_" in r_def.text

    # 2. 显式放行 RFC1918 时：不产生占位区间，L4 自定义词可覆写，且 SSH target 保留 IP 仅脱敏 USER
    p_rfc = RedactionPolicySnapshot(
        profile="strict",
        mask_ips=True,
        mask_private_ipv4=False,
        custom_terms=(CustomTermRule(term="10.99.99.99"),),
    )
    r_rfc = redact(
        "ssh=alice@10.20.30.40:2222 custom=10.99.99.99 pub=240.1.2.3",
        policy_snapshot=p_rfc,
        scope=RedactionScope(),
    )
    assert "@10.20.30.40:2222" in r_rfc.text
    assert "alice" not in r_rfc.text
    assert "{{CUSTOM_TERM_" in r_rfc.text and "10.99.99.99" not in r_rfc.text
    assert "240.1.2.3" not in r_rfc.text and "{{IPV4_" in r_rfc.text

    # 3. classify_mac_address I/G 与 U/L 位分类
    assert classify_mac_address("00:00:00:00:00:00")[1] == "unspecified"
    assert classify_mac_address("FF-FF-FF-FF-FF-FF")[1] == "broadcast"
    assert classify_mac_address("01:80:c2:00:00:0e")[1] == "ieee_link_local_multicast"
    assert classify_mac_address("02:11:22:33:44:55")[1] == "local_unicast"
    assert classify_mac_address("00:11:22:33:44:55")[1] == "global_unicast"
    assert classify_mac_address("01:00:5e:00:00:01")[1] == "multicast"


# ---------- RC-D: Layer A / Layer B 在线增量缓存 ----------


def test_rc_d_incremental_cache_parity_invalidation_and_model_switch_reuse(
    tmp_path: Path,
) -> None:
    home = tmp_path / "xsg-home"
    home.mkdir(mode=0o700)
    identity = load_or_create_local_user_identity(home)

    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/srv/demo/Orchid",))
    messages = [
        {"role": "system", "content": "Working in /srv/demo/Orchid"},
        {"role": "user", "content": "Inspect /srv/demo/Orchid/app.py"},
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read files under /srv/demo/Orchid",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ]

    root = PrivacyScope(identity=identity)
    r1 = root.partition("openai", "https://a.invalid", "cred-a", "openai-chat", session_id="s1")
    r2 = root.partition("anthropic", "https://b.invalid", "cred-b", "anthropic", session_id="s1")

    # 首次请求：全量未命中
    v1 = transform_outbound_request(messages, tools, policy=policy, scope=r1)
    assert v1.safe_events[0]["cache_hits"] == 0
    assert v1.safe_events[0]["cache_misses"] == 3

    # 第二次请求（追加新消息）：历史消息与工具定义命中 Layer A，且与冷启动全量字节级一致
    messages_turn2 = [*messages, {"role": "user", "content": "Check /srv/demo/Orchid/lib.py"}]
    v2 = transform_outbound_request(messages_turn2, tools, policy=policy, scope=r1)
    assert v2.safe_events[0]["cache_hits"] == 3
    assert v2.safe_events[0]["cache_misses"] == 1

    fresh = PrivacyScope(identity=identity).partition(
        "openai", "https://a.invalid", "cred-a", "openai-chat", session_id="s1"
    )
    v_full = transform_outbound_request(messages_turn2, tools, policy=policy, scope=fresh)
    assert v2.redacted_messages == v_full.redacted_messages
    assert v2.redacted_tools == v_full.redacted_tools
    assert v2.counts == v_full.counts
    assert v2.issued_aliases == v_full.issued_aliases

    # 模型切换（r1 -> r2）：共享 Layer A 命中，同时 Layer B 授权仍隔离
    v_switch = transform_outbound_request(messages_turn2, tools, policy=policy, scope=r2)
    assert v_switch.safe_events[0]["cache_hits"] == 4
    assert v_switch.redacted_messages == v_full.redacted_messages
    assert not r2.confirmed_aliases(v_switch.scope_generation)

    # known-secret 变化触发自动失效（cache_invalidations == 1），新凭据绝不漏出
    messages_secret = [
        *messages_turn2,
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps({"password": "new_runtime_secret_xyz"}),
        },
    ]
    v_inv = transform_outbound_request(messages_secret, tools, policy=policy, scope=r1)
    assert v_inv.safe_events[0]["cache_invalidations"] == 1
    assert "new_runtime_secret_xyz" not in json.dumps(v_inv.redacted_messages)


# ---------- 实验性标识与 LLM-First 架构红线契约 ----------


def test_experimental_ui_markers_and_agents_llm_first_principle() -> None:
    root = Path(__file__).resolve().parents[1]
    agents_md = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert "LLM" in agents_md and "模型可见接口" in agents_md

    dialogs_js = (root / "src/xsgent/web/static/js/dialogs.js").read_text(encoding="utf-8")
    panel_js = (root / "src/xsgent/web/static/js/privacy_panel.js").read_text(encoding="utf-8")
    app_css = (root / "src/xsgent/web/static/app.css").read_text(encoding="utf-8")

    assert "experimental-badge" in dialogs_js and "实验性" in dialogs_js
    assert "性能" in dialogs_js and "LLM" in dialogs_js
    assert "experimental-badge" in panel_js and "实验性" in panel_js
    assert "性能" in panel_js and "LLM" in panel_js
    assert ".experimental-badge" in app_css


def test_rc_incremental_cache_bounds_and_real_eviction() -> None:
    cache = _SegmentCache(max_entries=16, max_bytes=4096)
    entry = _CachedSegment("a" * 500, (), frozenset(), ())
    cache.put(b"first", entry)
    assert cache.get(b"first") is entry
    cache.put(b"huge", _CachedSegment("x" * 20000, (), frozenset(), ()))
    assert cache.get(b"huge") is None
    cache.check_env_fingerprint(b"old")
    assert cache.check_env_fingerprint(b"new") == 1
    assert cache.get(b"first") is None
    assert cache._bytes == 0


def test_rc_diagnostic_defaults_and_legacy_privacy() -> None:
    from xsgent.config import PrivacyProxySettings, parse_privacy_proxy

    fresh = PrivacyProxySettings()
    assert not fresh.enabled and not fresh.mask_project_titles
    assert fresh.mask_private_ipv4 is False and fresh.mask_private_ipv6 is False
    legacy = parse_privacy_proxy({"enabled": True, "mask_ips": True})
    assert legacy.mask_private_ipv4 is None and legacy.mask_private_ipv6 is None
    explicit = parse_privacy_proxy({"enabled": True, "mask_ips": True, "mask_private_ipv4": False})
    assert explicit.mask_private_ipv4 is False


def test_rc_technical_addresses_are_not_pii_and_url_userinfo_is_masked() -> None:
    policy = RedactionPolicySnapshot(
        profile="strict",
        mask_private_ipv4=False,
        mask_private_ipv6=False,
        preserve_url_structure=True,
    )
    text = (
        "IP address: 10.23.45.67\nIPv6 address: fd12::abcd\n"
        "https://fixture.invalid@fixture.invalid/path\n"
        r"C:\Users\Synthetic User\notes.txt"
    )
    clean = redact(text, policy_snapshot=policy, scope=RedactionScope()).text
    assert "10.23.45.67" in clean and "fd12::abcd" in clean
    assert "fixture.invalid" not in clean
    assert "Synthetic User" not in clean and "notes.txt" in clean


def test_rc_persistent_reset_revokes_grants_without_changing_alias(tmp_path: Path) -> None:
    root = PrivacyScope(identity=load_or_create_local_user_identity(tmp_path))
    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/srv/fixture",))
    msg = [{"role": "user", "content": "inspect /srv/fixture"}]
    first = root.partition("a", "https://a.invalid", "key-a", "openai-chat")
    sent = transform_outbound_request(msg, None, policy=policy, scope=first)
    first.confirm_issued(sent.issued_aliases, sent.scope_generation)
    root.reset()
    second = root.partition("a", "https://a.invalid", "key-a", "openai-chat")
    new = transform_outbound_request(msg, None, policy=policy, scope=second)
    assert sent.issued_aliases == new.issued_aliases
    assert not second.confirmed_aliases(new.scope_generation)
