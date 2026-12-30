"""本机用量概览聚合测试：世界经典书目阶梯、防子代理重复计费、缺字段回填、过滤、热力图与磁盘缓存。"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.view import usage_overview
from xsgent.app.view.usage_overview import (
    UNKNOWN_MODEL,
    book_equivalence,
    build_usage_overview,
)
from xsgent.config import ModelPrice, Settings


def _write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n"
    path.write_text(text, encoding="utf-8")


def _local_iso(d: date, hour: int = 12) -> str:
    return datetime(d.year, d.month, d.day, hour, 0, 0).astimezone().isoformat()


def test_book_equivalence_zero_and_all_eight_world_classics() -> None:
    zero = book_equivalence(0)
    assert zero["level"] == 0
    assert zero["tierName"] == "未启程"
    assert zero["formattedCount"] == "0"
    assert "书写你的第一篇章" in zero["summary"]
    assert zero["nextTier"]["level"] == 1
    assert zero["nextTier"]["threshold"] == 2_500
    assert zero["nextTier"]["progress"] == 0.0
    assert len(zero["tiers"]) == 8

    cases = [
        (1, 0, "未启程", "《麦琪的礼物》", "欧·亨利", "<0.1"),
        (2_500, 1, "短篇初逢", "《麦琪的礼物》", "欧·亨利", "1"),
        (29_999, 1, "短篇初逢", "《麦琪的礼物》", "欧·亨利", "12"),
        (30_000, 2, "星际童话", "《小王子》", "圣埃克苏佩里", "1.2"),
        (199_999, 2, "星际童话", "《小王子》", "圣埃克苏佩里", "8"),
        (200_000, 3, "魔幻长卷", "《百年孤独》", "马尔克斯", "1.1"),
        (1_500_000, 4, "全集殿堂", "《莎士比亚全集》", "莎士比亚", "1.2"),
        (15_000_000, 5, "文学长河", "《人间喜剧》全集", "巴尔扎克", "1.5"),
        (150_000_000, 6, "百科典藏", "《大英百科全书》", "32 卷全本", "2.5"),
        (438_000_000, 6, "百科典藏", "《大英百科全书》", "32 卷全本", "7.3"),
        (1_500_000_000, 7, "文明总汇", "《四库全书》", "清代大型丛书", "1.2"),
        (15_000_000_000, 8, "世界书海", "《古腾堡世界书库》", "约 7 万册公版经典", "2.5"),
        (120_000_000_000, 8, "世界书海", "《古腾堡世界书库》", "约 7 万册公版经典", "20"),
    ]
    for tokens, level, tier_name, title, author, formatted in cases:
        res = book_equivalence(tokens)
        assert res["level"] == level, f"tokens={tokens}"
        assert res["tierName"] == tier_name, f"tokens={tokens}"
        assert res["title"] == title, f"tokens={tokens}"
        assert res["author"] == author, f"tokens={tokens}"
        assert res["formattedCount"] == formatted, f"tokens={tokens} got={res['formattedCount']}"
        assert title in res["summary"]
        if level < 8:
            assert res["nextTier"] is not None
            assert res["nextTier"]["level"] == level + 1
            assert 0.0 <= res["nextTier"]["progress"] <= 1.0
        else:
            assert res["nextTier"] is None

    assert book_equivalence(438_000_000)["summary"] == (
        "你的 Token 用量相当于 7.3 套《大英百科全书》。"
    )


def test_skips_child_sessions_and_avoids_double_counting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("XSGENT_HOME", str(home))
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    proj = tmp_path / "proj-a"
    proj.mkdir()
    today = date(2026, 6, 15)

    # 根会话：主会话 1000 + 子代理 completed 600 = 1600
    _write_jsonl(
        sessions_dir / "root-1.jsonl",
        [
            {"type": "meta", "id": "root-1", "created_at": _local_iso(today), "cwd": str(proj)},
            {
                "type": "message",
                "message": {"role": "user", "content": "hi"},
                "at": _local_iso(today),
            },
            {
                "type": "message",
                "message": {"role": "assistant", "content": "ok"},
                "at": _local_iso(today),
            },
            {
                "type": "usage",
                "prompt_tokens": 800,
                "completion_tokens": 200,
                "total_tokens": 1000,
                "cached_tokens": 400,
                "model": "gpt-test",
                "at": _local_iso(today),
            },
            {
                "type": "subagent/completed",
                "child_id": "child-1",
                "model": "sub-model",
                "at": _local_iso(today),
                "usage": {
                    "prompt_tokens": 500,
                    "completion_tokens": 100,
                    "total_tokens": 600,
                    "cached_tokens": 100,
                },
            },
        ],
    )
    # 对应的子会话 JSONL：含同样的 600 tokens，必须被跳过
    _write_jsonl(
        sessions_dir / "child-1.jsonl",
        [
            {
                "type": "meta",
                "id": "child-1",
                "parent_id": "root-1",
                "root_id": "root-1",
                "depth": 1,
                "created_at": _local_iso(today),
                "cwd": str(proj),
            },
            {
                "type": "message",
                "message": {"role": "user", "content": "sub"},
                "at": _local_iso(today),
            },
            {
                "type": "usage",
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "total_tokens": 600,
                "cached_tokens": 100,
                "model": "sub-model",
                "at": _local_iso(today),
            },
        ],
    )

    overview = build_usage_overview(store, include_temp=True, today=today)
    totals = overview["totals"]
    assert totals["sessions"] == 1
    assert totals["messages"] == 2
    assert totals["mainTokens"] == 1000
    assert totals["subagentTokens"] == 600
    assert totals["totalTokens"] == 1600
    assert totals["promptTokens"] == 1300
    assert totals["cachedTokens"] == 500
    assert totals["cacheHitRate"] == pytest.approx(500 / 1300, rel=1e-3)
    assert totals["mainShare"] == pytest.approx(1000 / 1600, rel=1e-3)
    assert totals["subagentShare"] == pytest.approx(600 / 1600, rel=1e-3)
    models = {m["model"]: m for m in overview["models"]}
    assert set(models) == {"gpt-test", "sub-model"}
    assert models["sub-model"]["totalTokens"] == 600


def test_backfills_missing_model_and_date_from_llm_call_and_session_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    proj = tmp_path / "proj"
    proj.mkdir()
    d_created = date(2026, 6, 1)
    d_call = date(2026, 6, 10)

    _write_jsonl(
        sessions_dir / "legacy-1.jsonl",
        [
            {
                "type": "meta",
                "id": "legacy-1",
                "created_at": _local_iso(d_created),
                "cwd": str(proj),
            },
            {"type": "message", "message": {"role": "user", "content": "q1"}},
            # 缺 model 与 at，紧跟的 llm/call(ok) 应当回填两者
            {
                "type": "usage",
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "cached_tokens": 20,
                "cache_write_tokens": 40,
            },
            {
                "type": "llm/call",
                "status": "ok",
                "model": "filled-model",
                "at": _local_iso(d_call),
            },
            # session/model 之后的 usage 缺 model，应继承 session/model
            {"type": "session/model", "model": "inherited-model", "at": _local_iso(d_call)},
            {
                "type": "usage",
                "prompt_tokens": 200,
                "completion_tokens": 100,
                "total_tokens": 300,
                "cached_tokens": 0,
            },
            # 回到无 model 状态，应归类为未知模型，且 mostUsedModel 仍选已知模型
            {"type": "session/model", "model": None, "at": _local_iso(d_call)},
            {
                "type": "usage",
                "prompt_tokens": 900,
                "completion_tokens": 100,
                "total_tokens": 1000,
                "cached_tokens": 0,
            },
        ],
    )

    settings = Settings(
        api_key=SecretStr("test-key"),
        pricing=(
            ModelPrice(
                model="filled-model",
                input_per_million=2.0,
                cached_input_per_million=0.5,
                cache_write_per_million=3.0,
                output_per_million=4.0,
                currency="USD",
            ),
        ),
    )
    overview = build_usage_overview(store, settings=settings, include_temp=True, today=d_call)
    models = {m["model"]: m for m in overview["models"]}
    assert models["filled-model"]["totalTokens"] == 150
    assert models["filled-model"]["cost"] == "$0.000410"
    assert models["inherited-model"]["totalTokens"] == 300
    assert models[UNKNOWN_MODEL]["totalTokens"] == 1000
    # 最常用模型优先选已知模型，忽略未知模型
    assert overview["totals"]["mostUsedModel"]["model"] == "inherited-model"
    # 回填日期后，150 tokens 应落在 d_call 而非 d_created
    flat = {c["date"]: c for w in overview["heatmap"]["weeks"] for c in w if c is not None}
    assert flat[d_call.isoformat()]["tokens"] == 1450
    assert flat[d_created.isoformat()]["tokens"] == 0


def test_filters_workspace_archived_days_temp_and_blank_drafts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    real_temp = Path("/tmp") / f"xsgent-ov-temp-{os.getpid()}"
    proj_a.mkdir()
    proj_b.mkdir()
    today = date(2026, 6, 20)
    d_old = today - timedelta(days=40)
    d_10 = today - timedelta(days=10)
    d_2 = today - timedelta(days=2)

    # 活动会话 A（近 3 天 + 40 天前各一条）
    _write_jsonl(
        sessions_dir / "s-a.jsonl",
        [
            {"type": "meta", "id": "s-a", "created_at": _local_iso(d_old), "cwd": str(proj_a)},
            {
                "type": "message",
                "message": {"role": "user", "content": "old"},
                "at": _local_iso(d_old),
            },
            {
                "type": "usage",
                "total_tokens": 500,
                "prompt_tokens": 400,
                "completion_tokens": 100,
                "at": _local_iso(d_old),
            },
            {
                "type": "message",
                "message": {"role": "user", "content": "new"},
                "at": _local_iso(d_2),
            },
            {
                "type": "usage",
                "total_tokens": 300,
                "prompt_tokens": 200,
                "completion_tokens": 100,
                "at": _local_iso(d_2),
            },
        ],
    )
    # 归档会话 B（10 天前）
    _write_jsonl(
        sessions_dir / "s-b.jsonl",
        [
            {"type": "meta", "id": "s-b", "created_at": _local_iso(d_10), "cwd": str(proj_b)},
            {
                "type": "message",
                "message": {"role": "user", "content": "b"},
                "at": _local_iso(d_10),
            },
            {
                "type": "usage",
                "total_tokens": 1000,
                "prompt_tokens": 800,
                "completion_tokens": 200,
                "at": _local_iso(d_10),
            },
            {"type": "session/archive", "archived": True, "at": _local_iso(d_10)},
        ],
    )
    # 空白草稿会话（无消息无用量）
    _write_jsonl(
        sessions_dir / "s-blank.jsonl",
        [
            {"type": "meta", "id": "s-blank", "created_at": _local_iso(today), "cwd": str(proj_a)},
        ],
    )
    # 临时目录会话（默认排除，include_temp=True 才计入）
    _write_jsonl(
        sessions_dir / "s-tmp.jsonl",
        [
            {"type": "meta", "id": "s-tmp", "created_at": _local_iso(today), "cwd": str(real_temp)},
            {
                "type": "message",
                "message": {"role": "user", "content": "t"},
                "at": _local_iso(today),
            },
            {
                "type": "usage",
                "total_tokens": 9999,
                "prompt_tokens": 9000,
                "completion_tokens": 999,
                "at": _local_iso(today),
            },
        ],
    )

    # 手动 mock is_temp_workspace 只针对 real_temp，避免 tmp_path 本身在 /tmp 下被误判
    orig_is_temp = usage_overview.is_temp_workspace
    monkeypatch.setattr(
        usage_overview,
        "is_temp_workspace",
        lambda p: (
            str(p).startswith(str(real_temp))
            or (orig_is_temp(p) and str(p) == str(real_temp))
        ),
    )

    # 全部项目 + 含归档 + 全部时间（排除空白与临时目录）
    ov_all = build_usage_overview(store, today=today)
    assert ov_all["totals"]["sessions"] == 2
    assert ov_all["totals"]["activeSessions"] == 1
    assert ov_all["totals"]["archivedSessions"] == 1
    assert ov_all["totals"]["totalTokens"] == 1800

    # 不含归档
    ov_active = build_usage_overview(store, include_archived=False, today=today)
    assert ov_active["totals"]["sessions"] == 1
    assert ov_active["totals"]["totalTokens"] == 800

    # 仅近 7 天（只命中 s-a 的 d_2）
    ov_7 = build_usage_overview(store, days=7, today=today)
    assert ov_7["totals"]["sessions"] == 1
    assert ov_7["totals"]["totalTokens"] == 300
    assert ov_7["totals"]["messages"] == 1

    # 仅近 30 天（命中 s-a d_2 + s-b d_10）
    ov_30 = build_usage_overview(store, days=30, today=today)
    assert ov_30["totals"]["sessions"] == 2
    assert ov_30["totals"]["totalTokens"] == 1300

    # 按项目过滤 A（projects 仍包含 A、B 方便切换）
    ov_a = build_usage_overview(store, workspace=str(proj_a), today=today)
    assert ov_a["totals"]["totalTokens"] == 800
    assert len(ov_a["projects"]) == 2
    assert any(
        p["workspace"] == str(proj_a.resolve()) and p["isSelected"]
        for p in ov_a["projects"]
    )

    # 指定 current_workspace 时，即使该项目无会话也出现在 projectOptions 中
    empty_proj = tmp_path / "proj-empty"
    ov_opt = build_usage_overview(store, current_workspace=str(empty_proj), today=today)
    assert any(o["workspace"] == str(empty_proj.resolve()) for o in ov_opt["projectOptions"])

    # include_temp=True 计入临时目录
    ov_tmp = build_usage_overview(store, include_temp=True, today=today)
    assert ov_tmp["totals"]["totalTokens"] == 1800 + 9999


def test_heatmap_26_weeks_levels_streak_and_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    proj = tmp_path / "proj"
    proj.mkdir()
    # 选一个周三，验证最后一列周四~周日为 None
    today = date(2026, 6, 17)
    assert today.weekday() == 2

    events: list[dict[str, Any]] = [
        {
            "type": "meta",
            "id": "s-hm",
            "created_at": _local_iso(today - timedelta(days=5)),
            "cwd": str(proj),
        }
    ]
    # 昨天、前天、大前天连续 3 天（今天无活动，streak 仍保持 3）+ 2 个跨量级活跃日
    day_values = [
        (today - timedelta(days=1), 100),
        (today - timedelta(days=2), 1_000),
        (today - timedelta(days=3), 10_000),
        (today - timedelta(days=12), 100_000),
        (today - timedelta(days=30), 10_000_000),
    ]
    for d, tok in day_values:
        events.append(
            {
                "type": "message",
                "message": {"role": "user", "content": "x"},
                "at": _local_iso(d),
            }
        )
        events.append(
            {
                "type": "usage",
                "total_tokens": tok,
                "prompt_tokens": tok,
                "completion_tokens": 0,
                "at": _local_iso(d),
            }
        )

    session_file = sessions_dir / "s-hm.jsonl"
    _write_jsonl(session_file, events)

    ov1 = build_usage_overview(store, include_temp=True, today=today)
    hm = ov1["heatmap"]
    assert len(hm["weeks"]) == 26
    assert all(len(w) == 7 for w in hm["weeks"])
    # 本周（最后列）周四..周日（索引 3..6）为 None
    last_col = hm["weeks"][-1]
    assert last_col[2]["date"] == today.isoformat()
    assert all(cell is None for cell in last_col[3:])
    assert hm["currentStreak"] == 3
    assert hm["activeDays"] == 5
    assert hm["maxDailyTokens"] == 10_000_000

    # 对数分位应产生多个不同色阶而非全被 10M 压成 1 级
    flat = {c["date"]: c for w in hm["weeks"] for c in w if c is not None}
    levels = {flat[d.isoformat()]["level"] for d, _ in day_values}
    assert levels == {1, 2, 3, 4}

    # 验证磁盘缓存已生成
    cache_files = list((tmp_path / "home" / "cache").glob("usage-overview-*.json"))
    assert len(cache_files) == 1

    # 第二次读取应直接命中缓存（不触发重新扫描）
    scan_calls = 0
    orig_scan = usage_overview._scan_session_file

    def _counting_scan(path: Path, st: os.stat_result) -> dict[str, Any]:
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan(path, st)

    monkeypatch.setattr(usage_overview, "_scan_session_file", _counting_scan)
    ov2 = build_usage_overview(store, include_temp=True, today=today)
    assert scan_calls == 0
    assert ov2["totals"]["totalTokens"] == ov1["totals"]["totalTokens"]

    # 追加新事件后，缓存应自动失效并重扫（且今天活跃后 streak 变 4）
    time.sleep(0.01)
    with session_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "usage",
                    "total_tokens": 500,
                    "prompt_tokens": 500,
                    "completion_tokens": 0,
                    "at": _local_iso(today),
                }
            )
            + "\n"
        )
    ov3 = build_usage_overview(store, include_temp=True, today=today)
    assert scan_calls == 1
    assert ov3["totals"]["totalTokens"] == ov1["totals"]["totalTokens"] + 500
    assert ov3["heatmap"]["currentStreak"] == 4

    # 删除会话文件后，缓存条目同步移除
    session_file.unlink()
    ov4 = build_usage_overview(store, include_temp=True, today=today)
    assert ov4["totals"]["sessions"] == 0
    assert ov4["totals"]["totalTokens"] == 0


def test_preceding_llm_call_backfill_and_remote_project_formatting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    today = date(2026, 6, 18)

    _write_jsonl(
        sessions_dir / "remote-1.jsonl",
        [
            {
                "type": "meta",
                "id": "remote-1",
                "created_at": _local_iso(today),
                "cwd": "/srv/repo",
                "remote": "ssh://alice@box",
            },
            {
                "type": "message",
                "message": {"role": "user", "content": "hi"},
                "at": _local_iso(today),
            },
            # llm/call 写在 usage 之前时也应回填 model
            {
                "type": "llm/call",
                "status": "ok",
                "model": "pre-call-model",
                "at": _local_iso(today),
            },
            {
                "type": "usage",
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "total_tokens": 600,
                "cached_tokens": 200,
                "at": _local_iso(today),
            },
        ],
    )

    ov = build_usage_overview(
        store,
        workspace="ssh://alice@box/srv/repo",
        current_workspace="ssh://bob@host/data/app",
        today=today,
    )
    assert ov["totals"]["totalTokens"] == 600
    assert any(m["model"] == "pre-call-model" for m in ov["models"])
    assert len(ov["projects"]) == 1
    proj = ov["projects"][0]
    assert proj["workspace"] == "ssh://alice@box/srv/repo"
    assert proj["remote"] == "alice@box"
    assert proj["name"] == "repo"
    assert proj["isSelected"] is True
    cur_opt = next(
        (o for o in ov["projectOptions"] if o["workspace"] == "ssh://bob@host/data/app"),
        None,
    )
    assert cur_opt is not None
    assert cur_opt["remote"] == "bob@host"
    assert cur_opt["name"] == "app"
