"""上下文原文快照库、差异对比与审计层缓存归因测试。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from _runtime_factories import make_agent

from xsgent.agent.context_snapshots import (
    ContextSnapshotStore,
    default_context_snapshot_store,
    redact_snapshot_text,
)
from xsgent.agent.session import SessionStore
from xsgent.app.audit import build_session_audit, diff_context_snapshots, format_audit_text


def test_save_dedup_atomic_and_reject_invalid_hash(tmp_path: Path) -> None:
    """内容寻址原子落盘、同哈希二次保存零重写，并拒绝非法哈希防止路径穿越。"""
    store = ContextSnapshotStore(tmp_path / "snaps")
    digest = "a1b2c3d4e5f6"
    p1 = store.save_prompt(digest, "基础指令\n\n# 规则\n保持简洁")
    assert p1.is_file()
    assert p1.name == f"prompt-{digest}.json"
    assert not list(store.base_dir.glob("*.tmp"))

    # 二次保存不同文本但同 hash：不重写内容
    original_bytes = p1.read_bytes()
    p2 = store.save_prompt(digest, "完全不同的内容不应覆盖")
    assert p2 == p1
    assert p2.read_bytes() == original_bytes
    assert store.has_snapshot("prompt", digest) is True
    assert store.has_snapshot("prompt", "000000") is False

    # 非法哈希拒绝（路径穿越、过短、非十六进制、大写）
    for bad in ("../evil", "a/b/c123", "abc12", "ABCDEF123456", "prompt-abcdef"):
        with pytest.raises(ValueError):
            store.save_prompt(bad, "x")
        with pytest.raises(ValueError):
            store.save_tools(bad, "[]")
        with pytest.raises(ValueError):
            store.diff_snapshots("prompt", bad, digest)
        assert store.has_snapshot("prompt", bad) is False
        assert store.load_prompt(bad) is None


def test_snapshot_redaction_for_prompt_and_tools(tmp_path: Path) -> None:
    """写入快照前自动脱敏常见凭据，且 tools JSON 结构保持合法。"""
    raw = (
        "key=sk-1234567890abcdef\n"
        "Authorization: Bearer super_secret_token_999\n"
        "gh=ghp_1234567890abcdefghij\n"
        "aws=AKIAIOSFODNN7EXAMPLE\n"
        "api_key=my_api_secret_val\n"
        "password=my_password_val\n"
        "token=my_token_val\n"
    )
    cleaned = redact_snapshot_text(raw)
    for leak in (
        "sk-1234567890abcdef",
        "super_secret_token_999",
        "ghp_1234567890abcdefghij",
        "AKIAIOSFODNN7EXAMPLE",
        "my_api_secret_val",
        "my_password_val",
        "my_token_val",
    ):
        assert leak not in cleaned

    store = ContextSnapshotStore(tmp_path / "snaps")
    store.save_prompt("111111", raw)
    loaded_p = store.load_prompt("111111")
    assert loaded_p is not None
    assert "sk-1234567890abcdef" not in loaded_p["text"]
    assert "super_secret_token_999" not in loaded_p["text"]
    assert "my_api_secret_val" not in loaded_p["text"]

    tools_json = json.dumps(
        [
            {
                "type": "function",
                "function": {
                    "name": "call_api",
                    "description": "Use Bearer top_secret_bearer_token and sk-abcdef1234567890",
                    "parameters": {
                        "type": "object",
                        "properties": {"api_key": {"type": "string", "default": "raw_key_xyz"}},
                    },
                },
            }
        ]
    )
    store.save_tools("222222", tools_json)
    loaded_t = store.load_tools("222222")
    assert loaded_t is not None
    assert "top_secret_bearer_token" not in loaded_t["raw_json"]
    assert "sk-abcdef1234567890" not in loaded_t["raw_json"]
    # JSON 仍然可解析
    parsed = json.loads(loaded_t["raw_json"])
    assert isinstance(parsed, list)
    assert loaded_t["tools"][0]["name"] == "call_api"


def test_lru_pruning_by_max_files_and_max_bytes(tmp_path: Path) -> None:
    """超出 max_files 或 max_bytes 时按 mtime 从旧到新清理；去重命中刷新 mtime。"""
    store = ContextSnapshotStore(tmp_path / "snaps", max_files=2)
    p_a = store.save_prompt("aaaaaa", "alpha")
    os.utime(p_a, (1000, 1000))
    p_b = store.save_prompt("bbbbbb", "beta")
    os.utime(p_b, (2000, 2000))

    # 再次访问 aaaaaa 刷新 mtime，使其比 bbbbbb 更新
    store.save_prompt("aaaaaa", "alpha")
    assert p_b.stat().st_mtime <= p_a.stat().st_mtime

    # 写入第 3 个文件，应淘汰最旧的 bbbbbb
    store.save_prompt("cccccc", "gamma")
    assert store.has_snapshot("prompt", "bbbbbb") is False
    assert store.has_snapshot("prompt", "aaaaaa") is True
    assert store.has_snapshot("prompt", "cccccc") is True

    # 按字节数上限裁剪（单文件约 330–360 字节，上限 450 字节可容 1 个、容不下 2 个）
    byte_store = ContextSnapshotStore(tmp_path / "byte_snaps", max_files=10, max_bytes=450)
    b1 = byte_store.save_prompt("111111", "x" * 120)
    assert b1.is_file()
    os.utime(b1, (1000, 1000))
    time.sleep(0.01)
    byte_store.save_prompt("222222", "y" * 120)
    assert byte_store.has_snapshot("prompt", "111111") is False
    assert byte_store.has_snapshot("prompt", "222222") is True


def test_prompt_and_tools_diff_and_missing(tmp_path: Path) -> None:
    """验证 Prompt 段落 diff、Tools 增删改 diff、截断以及缺失快照兜底。"""
    store = ContextSnapshotStore(tmp_path / "snaps")
    prompt_v1 = "基础段\n\n# 规则\n旧规则\n\n# 将被删除\n旧内容"
    prompt_v2 = "基础段\n\n# 规则\n新规则更详细\n\n# 新增段\n新增说明"
    store.save_prompt("aaa111", prompt_v1)
    store.save_prompt("bbb222", prompt_v2)

    p_diff = store.diff_snapshots("prompt", "aaa111", "bbb222")
    assert p_diff["available"] is True
    assert p_diff["missing"] == []
    assert p_diff["first_changed_section"] == "规则"
    by_status = {item["title"]: item["status"] for item in p_diff["changed_sections"]}
    assert by_status == {"规则": "modified", "新增段": "added", "将被删除": "removed"}
    assert "-旧规则" in p_diff["unified_diff"]
    assert "+新规则更详细" in p_diff["unified_diff"]
    assert p_diff["truncated"] is False

    # 截断控制
    p_trunc = store.diff_snapshots("prompt", "aaa111", "bbb222", max_diff_lines=3)
    assert p_trunc["truncated"] is True
    assert len(p_trunc["unified_diff"].splitlines()) == 3

    # 缺失快照
    p_miss = store.diff_snapshots("prompt", "aaa111", "ffffff")
    assert p_miss["available"] is False
    assert p_miss["missing"] == ["ffffff"]
    assert p_miss["changed_sections"] == []

    # Tools Diff
    tools_v1 = json.dumps(
        [
            {"type": "function", "function": {"name": "read_file", "parameters": {"a": 1}}},
            {"type": "function", "function": {"name": "old_tool", "parameters": {}}},
        ]
    )
    tools_v2 = json.dumps(
        [
            {"type": "function", "function": {"name": "read_file", "parameters": {"a": 2}}},
            {"type": "function", "function": {"name": "new_tool", "parameters": {}}},
        ]
    )
    store.save_tools("ccc111", tools_v1)
    store.save_tools("ddd222", tools_v2)
    t_diff = store.diff_snapshots("tools", "ccc111", "ddd222")
    assert t_diff["available"] is True
    assert t_diff["added_tools"] == ["new_tool"]
    assert t_diff["removed_tools"] == ["old_tool"]
    assert t_diff["modified_tools"] == ["read_file"]
    assert '"old_tool"' in t_diff["unified_diff"]
    assert '"new_tool"' in t_diff["unified_diff"]

    t_miss = store.diff_snapshots("tools", "ccc111", "eee333")
    assert t_miss["available"] is False
    assert t_miss["missing"] == ["eee333"]


def test_build_session_audit_snapshots_and_cache_miss_breakdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_session_audit 汇总 context_and_cache.snapshots 与 cache_miss_breakdown。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    snap_store = default_context_snapshot_store()
    snap_store.save_prompt("111aaa", "基础\n\n# 规则\nv1")
    snap_store.save_prompt("222bbb", "基础\n\n# 规则\nv2")
    snap_store.save_tools("333ccc", json.dumps([{"name": "t1", "parameters": {}}]))

    sess_store = SessionStore(tmp_path / "sessions")
    sess = sess_store.create(tmp_path / "work")
    path = sess_store.path_for(sess.id)
    events = [
        {"type": "session/model", "model": "mock-model"},
        {
            "type": "context/snapshot",
            "at": "2026-12-25T10:00:00+08:00",
            "turn_id": "t1",
            "prompt_hash": "111aaa",
            "tools_hash": "333ccc",
            "system_prompt_tokens": 100,
            "tools_schema_tokens": 40,
            "prefix_sections": [
                {"title": "base", "hash": "h0", "tokens": 20},
                {"title": "规则", "hash": "r1", "tokens": 80},
            ],
        },
        {
            "type": "llm/call",
            "at": "2026-12-25T10:00:01+08:00",
            "turn_id": "t1",
            "model": "mock-model",
            "purpose": "main",
            "status": "ok",
            "usage": {"prompt_tokens": 1500, "cached_tokens": 0, "completion_tokens": 50},
        },
        {
            "type": "context/snapshot",
            "at": "2026-12-25T10:06:00+08:00",
            "turn_id": "t2",
            "prompt_hash": "222bbb",
            "tools_hash": "333ccc",
            "system_prompt_tokens": 110,
            "tools_schema_tokens": 40,
            "prefix_sections": [
                {"title": "base", "hash": "h0", "tokens": 20},
                {"title": "规则", "hash": "r2", "tokens": 90},
            ],
        },
        {
            "type": "llm/call",
            "at": "2026-12-25T10:06:01+08:00",
            "turn_id": "t2",
            "model": "mock-model",
            "purpose": "main",
            "status": "ok",
            "prefix_changed": True,
            "prefix_changed_sections": ["规则"],
            "usage": {"prompt_tokens": 1600, "cached_tokens": 0, "completion_tokens": 50},
        },
        {
            "type": "llm/call",
            "at": "2026-12-25T10:06:10+08:00",
            "turn_id": "t3",
            "model": "mock-model",
            "purpose": "main",
            "status": "ok",
            "usage": {"prompt_tokens": 1700, "cached_tokens": 0, "completion_tokens": 50},
        },
    ]
    with path.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

    audit = build_session_audit(sess_store, sess.id)
    ctx = audit["context_and_cache"]
    snaps = ctx["snapshots"]
    assert len(snaps) == 2
    assert snaps[0]["prompt_available"] is True
    assert snaps[0]["tools_available"] is True
    assert snaps[0]["prompt_changed"] is False
    assert snaps[0]["first_changed_section"] is None
    assert snaps[1]["prev_prompt_hash"] == "111aaa"
    assert snaps[1]["prompt_changed"] is True
    assert snaps[1]["tools_changed"] is False
    assert snaps[1]["first_changed_section"] == "规则"

    cmb = ctx["cache_miss_breakdown"]
    assert cmb["ttl_expiry_count"] == 1
    assert cmb["prefix_break_count"] == 1
    assert cmb["unexpected_miss_count"] == 1
    assert cmb["first_request_count"] == 1
    assert cmb["total_prompt_tokens"] == 4800
    assert cmb["total_cached_tokens"] == 0
    assert cmb["total_uncached_tokens"] == 4800

    txt = format_audit_text(audit)
    assert "缓存未命中归因：TTL过期 1 次 · 前缀变更 1 次 · 意外未命中 1 次" in txt
    assert "上下文快照：2 条（本地原文可用：Prompt 2 / Tools 2）" in txt


def test_diff_context_snapshots_redact_and_empty_fallback(tmp_path: Path) -> None:
    """diff_context_snapshots 默认二次脱敏，并对空 hash 返回友好 unavailable 结果。"""
    empty_res = diff_context_snapshots("prompt", "", None)
    assert empty_res["available"] is False
    assert empty_res["first_changed_section"] is None
    assert empty_res["changed_sections"] == []

    empty_tools = diff_context_snapshots("tools", None, "abcdef")
    assert empty_tools["available"] is False
    assert empty_tools["added_tools"] == []

    store = ContextSnapshotStore(tmp_path / "snaps")
    # 直接手写一份未脱敏快照，验证 audit 层二次脱敏生效
    p1 = store.path_for("prompt", "aaa111")
    p2 = store.path_for("prompt", "bbb222")
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text(
        json.dumps(
            {
                "kind": "prompt",
                "hash": "aaa111",
                "text": "base\n\n# Auth\ntoken=old_secret_value",
                "sections": [],
            }
        ),
        encoding="utf-8",
    )
    p2.write_text(
        json.dumps(
            {
                "kind": "prompt",
                "hash": "bbb222",
                "text": "base\n\n# Auth\nsk-abcdefghijklmnop1234",
                "sections": [],
            }
        ),
        encoding="utf-8",
    )

    redacted = diff_context_snapshots("prompt", "aaa111", "bbb222", redact=True, store=store)
    assert redacted["available"] is True
    assert "old_secret_value" not in redacted["unified_diff"]
    assert "sk-abcdefghijklmnop1234" not in redacted["unified_diff"]

    raw_res = diff_context_snapshots("prompt", "aaa111", "bbb222", redact=False, store=store)
    assert "sk-abcdefghijklmnop1234" in raw_res["unified_diff"]



async def test_agent_run_persists_context_snapshots_and_hub_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持久化会话运行回合会自动落盘 prompt/tools 快照，Web Hub 的 audit.context_diff 可直接对比。"""
    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.session import SessionStore
    from xsgent.agent.tools import ToolRegistry
    from xsgent.config import Settings
    from xsgent.llm import AssistantTurn, TextDelta, TurnComplete
    from xsgent.web.hub import Client, Hub, HubError

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    class _FakeLLM:
        model_name = "fake-model"
        api_kind = "openai-chat"
        provider_id = "default"

        async def stream_turn(
            self, messages: object, tools: object = None, response_format: object = None
        ):
            del messages, tools, response_format
            yield TextDelta("ok")
            yield TurnComplete(turn=AssistantTurn(content="ok", tool_calls=[]), usage=None)

    agent = make_agent(
        llm=_FakeLLM(),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session),
    )
    await agent.run(session, "hello")
    session.set_permission("read-only")
    await agent.run(session, "world")
    # ADR 0032：未清空快照前，权限切换不改写 system_prompt，不会产生新上下文快照
    assert len(build_session_audit(store, session.id)["context_and_cache"]["snapshots"]) == 1
    # 显式清空冻结快照（如 /prompt reload）后再跑回合，会产生带新 Permissions 的第二份快照
    session.clear_prompt_snapshots(reason="manual")
    await agent.run(session, "world reloaded")

    audit = build_session_audit(store, session.id)
    snapshots = audit["context_and_cache"]["snapshots"]
    assert len(snapshots) >= 2
    assert snapshots[0]["prompt_available"] is True
    assert snapshots[1]["prompt_available"] is True
    assert snapshots[1]["prompt_changed"] is True

    hub = Hub(settings=Settings(api_key="test"), root=tmp_path, store=store)  # type: ignore[arg-type]
    try:
        client = Client()
        diff = await hub.handle(client, "audit.context_diff",
            {
                "kind": "prompt",
                "fromHash": snapshots[0]["prompt_hash"],
                "toHash": snapshots[1]["prompt_hash"],
            },
        )
        assert diff["available"] is True
        assert diff["first_changed_section"] == "Permissions"
        assert "read-only" in diff["unified_diff"]

        with pytest.raises(HubError):
            await hub.handle(client, "audit.context_diff", {"kind": "invalid"})
    finally:
        await hub.aclose()
