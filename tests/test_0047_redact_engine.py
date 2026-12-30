"""47-A 统一结构化脱敏引擎与 Project 组验收测试（设计 0047 §12 R01–R15）。"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from xsgent.app.audit.redact import (
    RedactConfigError,
    RedactionSession,
    RedactRulesConfig,
    load_or_create_recipient_scope_key,
    redact_text,
)
from xsgent.redact_engine import (
    CustomTermRule,
    RedactionError,
    RedactionPolicySnapshot,
    RedactionScope,
    collect_project_titles,
    project_title_from_workspace,
    redact,
    resolve_exact,
)


def test_r01_same_scope_same_value_independent_of_scan_order() -> None:
    """R01: 同 scope 同值在不同扫描顺序下得到完全一致的 12 位小写 Base32 短码。"""
    key = b"K" * 32
    policy = RedactionPolicySnapshot(
        profile="strict",
        workspaces=("/home/demo/Alpha", "/home/demo/Beta"),
        project_titles=("Alpha", "Beta"),
    )
    scope_a = RedactionScope(key=key, purpose="audit", scope_id="s1")
    scope_b = RedactionScope(key=key, purpose="audit", scope_id="s1")

    res_a = redact(
        "first=/home/demo/Alpha second=/home/demo/Beta",
        policy_snapshot=policy,
        scope=scope_a,
    )
    res_b = redact(
        "second=/home/demo/Beta first=/home/demo/Alpha",
        policy_snapshot=policy,
        scope=scope_b,
    )

    ws_a = re.findall(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", res_a.text)
    ws_b = re.findall(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", res_b.text)
    assert len(ws_a) == 2 and len(ws_b) == 2
    assert ws_a[0] == ws_b[1]
    assert ws_a[1] == ws_b[0]


def test_r02_different_scopes_and_purposes_produce_distinct_non_cross_reversible_aliases() -> None:
    """R02: 不同导出包/接收域/purpose 产生不同短码且互不可逆。"""
    policy = RedactionPolicySnapshot(profile="strict", workspaces=("/home/demo/OrchidDemo",))
    s_export1 = RedactionScope(purpose="audit", scope_id="pkg-1")
    s_export2 = RedactionScope(purpose="audit", scope_id="pkg-2")
    s_proxy = RedactionScope(key=b"P" * 32, purpose="proxy", scope_id="provider:openai:sess-1")

    r1 = redact("/home/demo/OrchidDemo", policy_snapshot=policy, scope=s_export1)
    r2 = redact("/home/demo/OrchidDemo", policy_snapshot=policy, scope=s_export2)
    r3 = redact("/home/demo/OrchidDemo", policy_snapshot=policy, scope=s_proxy)

    assert len({r1.text, r2.text, r3.text}) == 3
    assert resolve_exact(r1.text, scope=s_export2) is None
    assert resolve_exact(r1.text, scope=s_proxy) is None
    assert resolve_exact(r3.text, scope=s_proxy) == "/home/demo/OrchidDemo"


def test_r03_forced_hash_collision_fails_closed_without_merging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R03: 强制 HMAC 碰撞时必须确定性中止，绝不静默合并不同原值。"""
    import xsgent.redact_engine as eng

    monkeypatch.setattr(eng, "derive_short_code", lambda *args, **kwargs: "aaaaaaaaaaaa")
    scope = RedactionScope(key=b"C" * 32, purpose="audit", scope_id="col")
    a1 = scope.alias_for("HOST", "alpha.internal")
    assert a1 == "{{HOST_aaaaaaaaaaaa}}"
    with pytest.raises(RedactionError) as exc_info:
        scope.alias_for("HOST", "beta.internal")
    assert exc_info.value.code == "PRIVACY_SCOPE_INVALID"


def test_r04_recipient_scope_key_atomic_creation_and_fail_closed_on_dirty_perms(
    tmp_path: Path,
) -> None:
    """R04: 合法首次原子创建 0600 密钥；脏权限或符号链接必须 Fail-closed。"""
    if os.name != "posix":
        with pytest.raises(RedactConfigError):
            load_or_create_recipient_scope_key("partner-a", base_dir=tmp_path)
        return
    os.chmod(tmp_path, 0o700)
    k1 = load_or_create_recipient_scope_key("partner-a", base_dir=tmp_path)
    k2 = load_or_create_recipient_scope_key("partner-a", base_dir=tmp_path)
    assert len(k1) == 32 and k1 == k2

    key_file = tmp_path / "audit-scope-partner-a.key"
    if os.name == "posix":
        os.chmod(key_file, 0o644)
        with pytest.raises(RedactConfigError):
            load_or_create_recipient_scope_key("partner-a", base_dir=tmp_path)

    # 符号链接拒绝
    target = tmp_path / "other.key"
    target.write_bytes(b"X" * 32)
    link_file = tmp_path / "audit-scope-linktest.key"
    link_file.symlink_to(target)
    with pytest.raises(RedactConfigError):
        load_or_create_recipient_scope_key("linktest", base_dir=tmp_path)
    link_dir = tmp_path / "alias-dir"
    link_dir.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RedactConfigError):
        load_or_create_recipient_scope_key("partner-b", base_dir=link_dir)


def test_r05_exact_case_preservation_for_paths_emails_and_terms() -> None:
    """R05: Linux 路径、邮箱 local-part、自定义词大小写还原必须精确保持原拼写。"""
    scope = RedactionScope(key=b"E" * 32, purpose="proxy", scope_id="case-test")
    policy = RedactionPolicySnapshot(
        profile="strict",
        workspaces=("/work/CaseA", "/work/casea"),
        custom_terms=(CustomTermRule(term="OrchidSecret", case_sensitive=False),),
    )
    text = (
        "/work/CaseA /work/casea "
        "Alice.Dev@corp-demo.internal alice.dev@corp-demo.internal "
        "OrchidSecret orchidsecret"
    )
    res = redact(text, policy_snapshot=policy, scope=scope)
    aliases = re.findall(r"\{\{[A-Z0-9]+(?:_[A-Z0-9]+)*_[a-z2-7]{12}\}\}", res.text)
    restored = [resolve_exact(a, scope=scope) for a in aliases]
    assert "/work/CaseA" in restored
    assert "/work/casea" in restored
    assert "Alice.Dev@corp-demo.internal" in restored
    assert "alice.dev@corp-demo.internal" in restored
    assert "OrchidSecret" in restored
    assert "orchidsecret" in restored


def test_r06_composite_url_with_credentials_and_sensitive_query_is_irreversible() -> None:
    """R06: 复合 URL 含 userinfo 口令或重复/大小写敏感 query 参数时必须单向不可逆。"""
    scope = RedactionScope(key=b"U" * 32, purpose="proxy", scope_id="url-test")
    policy = RedactionPolicySnapshot(profile="strict")
    sample = (
        "a=https://alice:TopSecret99@git.corp-demo.internal/org/repo.git#frag "
        "b=https://docs.python.org/3/library/re.html "
        "c=https://api.corp-demo.internal/v1?x=1&Token=secret_q1&token=secret_q2 "
        "d=https://docs.python.org/api?api_key=leak_me_999"
    )
    res = redact(sample, policy_snapshot=policy, scope=scope)
    for forbidden in (
        "TopSecret99",
        "secret_q1",
        "secret_q2",
        "leak_me_999",
        "api.corp-demo.internal",
    ):
        assert forbidden not in res.text
    # 纯公开文档 URL 放行
    assert "https://docs.python.org/3/library/re.html" in res.text
    # 含 L1 凭据的 URL 不进入可逆映射
    assert scope.entry_count() == 0


def test_r07_ssh_ipv4_ipv6_cidr_internal_host_and_version_exceptions() -> None:
    """R07: SSH、IPv4/IPv6/CIDR、内部域名正确分类；版本号与回环/文档 IP 不误杀。"""
    scope = RedactionScope(key=b"N" * 32, purpose="proxy", scope_id="net-test")
    policy = RedactionPolicySnapshot(profile="strict")
    sample = (
        "ssh=ops@10.20.30.40:2222 cidr=192.168.10.0/24 "
        "v6=fd12:3456:789a::1 host=db.prod.internal "
        "ver=v1.2.3.4 loop=127.0.0.1 doc=198.51.100.7 mail=demo.user@corp-demo.internal"
    )
    res = redact(sample, policy_snapshot=policy, scope=scope)
    for forbidden in (
        "ops@10.20.30.40",
        "192.168.10.0/24",
        "fd12:3456:789a::1",
        "db.prod.internal",
        "demo.user",
    ):
        assert forbidden not in res.text
    assert "v1.2.3.4" in res.text
    assert "127.0.0.1" in res.text
    assert "198.51.100.7" in res.text
    assert "{{EMAIL_" in res.text
    assert "{{USER_" in res.text and "@{{IPV4_" in res.text and ":2222" in res.text


def test_r08_windows_unc_remote_paths_unicode_and_crlf() -> None:
    """R08: Windows UNC/盘符、远端路径、中文空格与 CRLF 稳定分段，不调用本机 resolve。"""
    assert project_title_from_workspace(r"C:\Users\demo\OrchidDemo\\") == "OrchidDemo"
    assert project_title_from_workspace(r"\\fileserver\share\OrchidDemo") == "OrchidDemo"
    assert project_title_from_workspace("/home/remote_u/项目 甲", remote="devbox") == "项目 甲"
    assert project_title_from_workspace("devbox:/srv/OrchidDemo", remote="devbox") == "OrchidDemo"
    assert project_title_from_workspace("C:\\") == ""

    scope = RedactionScope(key=b"W" * 32, purpose="proxy", scope_id="win-test")
    policy = RedactionPolicySnapshot(profile="strict", workspaces=("/home/demo/项目 甲",))
    res = redact(
        "p1=/home/demo/项目 甲/a.py\r\np2=\\\\fileserver\\share\\secret.txt",
        policy_snapshot=policy,
        scope=scope,
    )
    assert "项目 甲" not in res.text
    assert "fileserver" not in res.text
    assert "\r\n" in res.text


def test_r09_crossing_overlap_conservatively_masks_union_without_leaking_fragments() -> None:
    """R09: 自定义词与路径/L1 部分交叉时保守遮盖整个风险 union，绝不留明文残片。"""
    scope = RedactionScope(key=b"O" * 32, purpose="proxy", scope_id="overlap")
    policy = RedactionPolicySnapshot(
        profile="strict",
        custom_terms=(CustomTermRule(term="corp-demo.internal/secret-tail"),),
    )
    res = redact("hit=dev.corp-demo.internal/secret-tail done", policy_snapshot=policy, scope=scope)
    assert "corp-demo.internal" not in res.text
    assert "secret-tail" not in res.text
    assert "done" in res.text


def test_r10_spoofed_placeholder_in_untrusted_input_is_never_trusted() -> None:
    """R10: 外部输入伪造形似短码字符串不会被当作已签发别名还原。"""
    scope = RedactionScope(key=b"S" * 32, purpose="proxy", scope_id="spoof")
    spoof = "{{WS_abcd234efghi}}"
    assert resolve_exact(spoof, scope=scope) is None
    policy = RedactionPolicySnapshot(profile="strict")
    res = redact(f"user wrote {spoof}", policy_snapshot=policy, scope=scope)
    assert spoof not in res.issued_aliases
    assert resolve_exact(spoof, scope=scope, issued_aliases=res.issued_aliases) is None


def test_r11_l1_secrets_irreversible_and_text_limit_fails_closed() -> None:
    """R11: L1 密钥绝不进入可逆映射；超限文本 Fail-closed 抛 PRIVACY_LIMIT。"""
    scope = RedactionScope(key=b"L" * 32, purpose="proxy", scope_id="l1")
    policy = RedactionPolicySnapshot(profile="strict", max_text_bytes=64)
    res = redact("key=sk-SYNTHETICTESTKEY1234567890abcdef", policy_snapshot=policy, scope=scope)
    assert "sk-SYNTHETICTESTKEY" not in res.text
    assert "<REDACTED:api_key_sk>" in res.text
    assert scope.entry_count() == 0

    with pytest.raises(RedactionError) as exc_info:
        redact("x" * 100, policy_snapshot=policy, scope=scope)
    assert exc_info.value.code == "PRIVACY_LIMIT"


def test_r12_r13_r14_r15_project_auto_group_shared_code_and_boundary_safety() -> None:
    """R12–R15: Project 标题自动提取、同名共享短码、通用短词保护与凭据不可逆。"""
    titles = collect_project_titles(
        [
            {"workspace": "/home/a/OrchidDemo", "place": "/home/a/OrchidDemo", "remote": None},
            {"workspace": "/home/b/OrchidDemo", "place": "/home/b/OrchidDemo", "remote": None},
            {"workspace": "/home/a/app", "place": "/home/a/app", "remote": None},
        ]
    )
    assert "OrchidDemo" in titles
    assert "app" in titles

    scope = RedactionScope(key=b"J" * 32, purpose="proxy", scope_id="proj")
    policy = RedactionPolicySnapshot(
        profile="strict",
        workspaces=("/home/a/OrchidDemo", "/home/b/OrchidDemo"),
        project_titles=titles,
    )

    # R12 & R13: 同名 Project 共享短码，但完整工作区路径仍各自独立为不同 WS 短码
    p1 = redact("OrchidDemo", policy_snapshot=policy, scope=scope, structured_field_kind="PROJECT")
    p2 = redact("OrchidDemo", policy_snapshot=policy, scope=scope, structured_field_kind="PROJECT")
    assert p1.text.startswith("Project_") and p1.text == p2.text

    line = redact(
        "ws1=/home/a/OrchidDemo/src ws2=/home/b/OrchidDemo/src title=OrchidDemo word=application",
        policy_snapshot=policy,
        scope=scope,
    )
    assert "OrchidDemo" not in line.text
    # R15: 通用短词 app 不应误伤 application，且路径内优先匹配 WS 而非把路径截断
    assert "application" in line.text
    ws_aliases = re.findall(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", line.text)
    assert len(ws_aliases) == 2 and ws_aliases[0] != ws_aliases[1]
    assert "{{Project_" in line.text

    # R15: 标题包含凭据时 L1 优先整体不可逆
    bad_title = redact(
        "sk-SYNTHETICTESTKEY1234567890abcdef",
        policy_snapshot=policy,
        scope=scope,
        structured_field_kind="PROJECT",
    )
    assert bad_title.text == "<REDACTED:secret>"


def test_47_a_audit_session_workspace_plus_keyword_no_longer_collapses_whole_line() -> None:
    """验证 47-0 发现的 0044 缺陷已根治：工作区含同名关键词时精确命中 WS 而不整行折叠。"""
    cfg = RedactRulesConfig()
    sess = RedactionSession(profile="strict", config=cfg, workspaces=["/home/demo/OrchidDemo"])
    out = redact_text(
        "ws=/home/demo/OrchidDemo/src/app.py loopback=127.0.0.1 mail=demo.user@corp-demo.internal",
        profile="strict",
        session=sess,
    )
    assert "<REDACTED:overlap>" not in out
    assert "OrchidDemo" not in out
    assert "demo.user" not in out
    assert "127.0.0.1" in out
    assert "{{WORKSPACE_" in out and "{{EMAIL_" in out
