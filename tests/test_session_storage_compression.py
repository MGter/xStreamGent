"""会话日志存储适配层与封存压缩的回归测试。"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from xsgent.agent.session import SessionError, SessionStore
from xsgent.agent.storage import codec as codec_mod
from xsgent.agent.storage import log as log_mod
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.agent.storage.manifest import manifest_path, segment_cache
from xsgent.agent.storage.types import CodecUnavailableError
from xsgent.app.view import usage_overview as uo
from xsgent.app.view.usage_overview import build_usage_overview
from xsgent.cli import main
from xsgent.llm import TokenUsage


def _requires_zstd() -> pytest.MarkDecorator:
    return pytest.mark.skipif(not codec_mod.codec_available("zstd"), reason="未安装 zstd 后端")


def _fill_session(store: SessionStore, cwd: Path, turns: int = 8, size: int = 120) -> Any:
    """创建一个写入足够多明文以触发封存的会话。"""
    session = store.create(cwd)
    for i in range(turns):
        session.append_message({"role": "user", "content": f"第{i}条 " + "数据" * size})
        session.append_message({"role": "assistant", "content": f"回答{i} " + "内容" * size})
        session.record_usage(
            TokenUsage(
                prompt_tokens=10 + i,
                completion_tokens=5 + i,
                total_tokens=15 + 2 * i,
            ),
            model="test-model",
        )
    return session


def _message_contents(session: Any) -> list[str]:
    return [str(m.get("content")) for m in session.messages]


# ---- 1. codec 与配置 ---------------------------------------------------------


def test_codec_gzip_roundtrip_and_select_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    data = ("会话日志压缩测试 " * 200).encode()
    packed = codec_mod.compress_bytes(data, "gzip")
    assert len(packed) < len(data)
    assert codec_mod.decompress_bytes(packed, "gzip", expected_size=len(data)) == data
    assert codec_mod.select_codec("off") == "raw"
    assert codec_mod.select_codec("gzip") == "gzip"

    monkeypatch.setattr(codec_mod, "_zstd_modules", lambda: ())
    assert codec_mod.select_codec("auto") == "gzip"
    assert codec_mod.select_codec("zstd") == "gzip"
    with pytest.raises(CodecUnavailableError, match="zstandard"):
        codec_mod.decompress_bytes(b"fake", "zstd", expected_size=10)


@_requires_zstd()
def test_codec_zstd_roundtrip() -> None:
    data = ("会话日志压缩测试 " * 200).encode()
    packed = codec_mod.compress_bytes(data, "zstd")
    assert len(packed) < len(data)
    assert codec_mod.decompress_bytes(packed, "zstd", expected_size=len(data)) == data
    assert codec_mod.select_codec("auto") == "zstd"
    assert codec_mod.segment_suffix("zstd") == ".jsonl.zst"


def test_storage_config_reads_section(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    cfg = tmp_path / "home" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        '[storage]\ncompression = "gzip"\nseal_bytes = 4096\nseal_hard_bytes = 65536\n',
        encoding="utf-8",
    )
    store = SessionStore(tmp_path / "sessions")
    assert store._log.compression == "gzip"  # type: ignore[attr-defined]
    assert store._log.seal_bytes == 4096  # type: ignore[attr-defined]
    assert store._log.seal_hard_bytes == 65536  # type: ignore[attr-defined]

    cfg.write_text('[storage]\ncompression = "bogus"\nseal_bytes = -1\n', encoding="utf-8")
    fallback = SessionStore(tmp_path / "sessions")
    assert fallback._log.compression == "auto"  # type: ignore[attr-defined]
    assert fallback._log.seal_bytes == 1024 * 1024  # type: ignore[attr-defined]


# ---- 2. 封存与逻辑流一致性 ----------------------------------------------------


def test_seal_compress_and_reload_equivalence(tmp_path: Path) -> None:
    segment_cache.clear()
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    before = store.export_plaintext(session.id)
    assert store.path_for(session.id).stat().st_size >= 1024

    result = store.seal_if_needed(session.id)
    assert result.status == "sealed"
    assert result.segment is not None and result.segment.endswith(".jsonl.gz")
    active = store.path_for(session.id)
    assert active.stat().st_size == 0
    archive = sessions_dir / session.id / "archive"
    assert manifest_path(sessions_dir, session.id).is_file()
    seg_files = [p for p in archive.iterdir() if p.name.startswith("seg-")]
    assert len(seg_files) == 1
    assert seg_files[0].stat().st_size < len(before.encode())

    # 新进程（新 SessionStore）冷加载：逻辑消息、用量与明文导出都与封存前一致
    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    loaded = fresh.load(session.id)
    assert _message_contents(loaded) == _message_contents(session)
    assert loaded.usage.total_tokens == session.usage.total_tokens
    assert fresh.export_plaintext(session.id) == before
    assert b"\n".join(fresh.iter_lines(session.id)).decode() + "\n" == before

    # 列表摘要与用量统计仍看到完整会话
    summaries = fresh.list_sessions(include_temp=True)
    assert [row.id for row in summaries] == [session.id]
    assert summaries[0].message_count == len(session.messages)
    assert summaries[0].usage.total_tokens == session.usage.total_tokens
    usage_before = build_usage_overview(store, include_temp=True)["totals"]
    usage_after = build_usage_overview(fresh, include_temp=True)["totals"]
    assert usage_after["totalTokens"] == usage_before["totalTokens"]
    assert usage_after["messages"] == usage_before["messages"]


def test_multi_segment_and_incremental_after_seal(tmp_path: Path) -> None:
    segment_cache.clear()
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id).status == "sealed"
    logical_after_first = store.logical_size(session.id)

    loaded = store.load(session.id)
    for i in range(10):
        loaded.append_message({"role": "user", "content": f"封存后追加{i} " + "追加" * 150})
    assert store.logical_size(session.id) > logical_after_first
    second = store.seal_if_needed(session.id)
    assert second.status == "sealed"
    assert second.segment is not None and second.segment.startswith("seg-000002")

    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    reloaded = fresh.load(session.id)
    assert len(reloaded.messages) == len(loaded.messages)
    assert _message_contents(reloaded) == _message_contents(loaded)
    assert fresh.verify_session(session.id) == []
    assert fresh.seal_if_needed(session.id).status == "skipped"
    assert fresh.seal_if_needed(session.id, force=True).status == "empty"


def test_seal_threshold_and_disabled(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024 * 1024)
    session = _fill_session(store, tmp_path, turns=1, size=4)
    assert store.seal_if_needed(session.id).status == "skipped"
    assert store.seal_if_needed(session.id, force=True).status == "sealed"

    off_store = SessionStore(tmp_path / "off", compression="off", seal_bytes=64)
    off_session = _fill_session(off_store, tmp_path, turns=3, size=20)
    assert off_store.seal_if_needed(off_session.id, force=True).status == "disabled"
    assert not (tmp_path / "off" / off_session.id).exists()


# ---- 3. 崩溃恢复与损坏处理 ----------------------------------------------------


def test_crash_after_manifest_before_trim_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    before = store.export_plaintext(session.id)

    def _crash(_self: Any, *_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated crash before active trim")

    monkeypatch.setattr(log_mod.LocalSessionLog, "_finalize_active", _crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        store.seal_if_needed(session.id)
    monkeypatch.undo()
    # 活跃段仍带着已封存前缀，清单也已指向封存段
    assert store.path_for(session.id).stat().st_size > 0
    manifest = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    assert manifest["sealed_bytes"] > manifest["active_base"]

    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    assert fresh.export_plaintext(session.id) == before
    loaded = fresh.load(session.id)
    assert _message_contents(loaded) == _message_contents(session)

    # 追加与再次封存应自动回收重复前缀并保持逻辑流一致
    loaded.append_message({"role": "user", "content": "崩溃恢复后追加 " + "数据" * 200})
    assert fresh.seal_if_needed(session.id).status == "sealed"
    manifest2 = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    assert manifest2["sealed_bytes"] == manifest2["active_base"]
    assert fresh.export_plaintext(session.id).count("崩溃恢复后追加") == 1
    assert fresh.verify_session(session.id) == []


def test_crash_after_active_replace_before_manifest_normalize(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    before = store.export_plaintext(session.id)

    orig_save = log_mod.save_manifest

    def _flaky(directory: Path, session_id: str, manifest: Any) -> None:
        if manifest.sealed_bytes > 0 and manifest.active_base == manifest.sealed_bytes:
            raise OSError("simulated crash before manifest normalize")
        orig_save(directory, session_id, manifest)

    monkeypatch.setattr(log_mod, "save_manifest", _flaky)
    with pytest.raises(OSError, match="simulated crash"):
        store.seal_if_needed(session.id)
    monkeypatch.undo()
    # 活跃段已被截空，但清单仍标记有待截前缀
    assert store.path_for(session.id).stat().st_size == 0

    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    assert fresh.export_plaintext(session.id) == before
    loaded = fresh.load(session.id)
    assert _message_contents(loaded) == _message_contents(session)
    assert fresh.seal_if_needed(session.id).status == "trimmed"
    manifest = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    assert manifest["sealed_bytes"] == manifest["active_base"]


def test_corrupted_manifest_surfaces_error_and_skips_listing(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id).status == "sealed"
    manifest_path(sessions_dir, session.id).write_text("{broken", encoding="utf-8")

    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    with pytest.raises(SessionError):
        fresh.load(session.id)
    assert fresh.list_sessions(include_temp=True) == []


# ---- 4. 并发、锁与解压回退 ----------------------------------------------------


def test_seal_busy_when_io_lock_held(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    session = _fill_session(store, tmp_path)
    lock_path = sessions_dir / f"{session.id}.io.lock"
    with hold_io_lock(lock_path, exclusive=True, blocking=True):
        assert store.seal_if_needed(session.id, force=True, blocking=False).status == "busy"


def test_concurrent_append_and_seal_keep_all_events(tmp_path: Path) -> None:
    segment_cache.clear()
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = store.create(tmp_path)
    per_thread = 25
    workers = 4
    errors: list[BaseException] = []
    stop = threading.Event()

    def writer(worker: int) -> None:
        try:
            for i in range(per_thread):
                content = f"w{worker}-{i} " + "内容" * 60
                store.append_event(
                    session.id,
                    {"type": "message", "message": {"role": "user", "content": content}},
                )
        except BaseException as exc:
            errors.append(exc)

    def sealer() -> None:
        try:
            while not stop.is_set():
                store.seal_if_needed(session.id, force=True, blocking=False)
        except BaseException as exc:
            errors.append(exc)

    sealer_thread = threading.Thread(target=sealer)
    sealer_thread.start()
    threads = [threading.Thread(target=writer, args=(w,)) for w in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop.set()
    sealer_thread.join()
    assert errors == []

    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    events = fresh.read_events(session.id)
    contents = {ev["message"]["content"].split(" ")[0] for ev in events if ev["type"] == "message"}
    expected = {f"w{w}-{i}" for w in range(workers) for i in range(per_thread)}
    assert expected <= contents
    assert fresh.verify_session(session.id) == []
    loaded = fresh.load(session.id)
    assert len(loaded.messages) >= workers * per_thread


def test_decompress_restores_plaintext_file(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    before = store.export_plaintext(session.id)
    assert store.seal_if_needed(session.id).status == "sealed"
    size = store.decompress_session(session.id)
    assert size == len(before.encode())
    assert not (sessions_dir / session.id / "archive").exists()
    assert store.path_for(session.id).read_text(encoding="utf-8") == before
    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    assert _message_contents(fresh.load(session.id)) == _message_contents(session)


# ---- 5. CLI 子命令 ------------------------------------------------------------


def test_cli_sessions_compact_verify_export_decompress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    runner = CliRunner()
    sessions_dir = tmp_path / "home" / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, Path.cwd())
    before = store.export_plaintext(session.id)

    result = runner.invoke(main, ["sessions", "compact", "--id", session.id])
    assert result.exit_code == 0, result.output
    assert "已封存" in result.output

    result = runner.invoke(main, ["sessions", "verify", "--id", session.id])
    assert result.exit_code == 0, result.output

    out_file = tmp_path / "export.jsonl"
    result = runner.invoke(main, ["sessions", "export", session.id, "--out", str(out_file)])
    assert result.exit_code == 0, result.output
    assert out_file.read_text(encoding="utf-8") == before

    result = runner.invoke(main, ["sessions", "decompress", session.id])
    assert result.exit_code == 0, result.output
    assert store.path_for(session.id).read_text(encoding="utf-8") == before

    # 列表默认行为仍可用
    result = runner.invoke(main, ["sessions"])
    assert result.exit_code == 0, result.output
    assert session.id in result.output


def test_manifest_tamper_detected_by_verify(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id).status == "sealed"
    archive = sessions_dir / session.id / "archive"
    seg = next(p for p in archive.iterdir() if p.name.startswith("seg-"))
    # 篡改压缩段内容：verify 应报告解压/长度/sha 不匹配
    original = seg.read_bytes()
    tampered = bytearray(original)
    tampered[len(tampered) // 2] ^= 0xFF
    seg.write_bytes(bytes(tampered))
    segment_cache.clear()
    problems = store.verify_session(session.id)
    assert problems


def test_segment_sha_matches_manifest(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id).status == "sealed"
    manifest = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    seg_meta = manifest["segments"][0]
    seg_path = sessions_dir / session.id / "archive" / seg_meta["file"]
    import gzip

    plain = gzip.decompress(seg_path.read_bytes())
    assert len(plain) == seg_meta["plain_bytes"]
    assert hashlib.sha256(plain).hexdigest() == seg_meta["plain_sha256"]


# ---- 6. 清单摘要：冷扫描不解压封存段 ------------------------------------------


def test_index_summary_avoids_segment_decompression_on_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    segment_cache.clear()
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    session = _fill_session(store, tmp_path)
    expected_count = len(session.messages)
    assert store.seal_if_needed(session.id).status == "sealed"

    manifest = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    summary = manifest["summaries"]["session_index"]
    assert summary["v"] == 1
    assert summary["covered_bytes"] == manifest["sealed_bytes"]
    assert summary["data"]["mc"] == expected_count

    def _forbid(self: Any, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("冷列表不应解压封存段")

    monkeypatch.setattr(log_mod.LocalSessionLog, "_segment_plain", _forbid)

    # 清掉磁盘索引缓存，模拟完全冷启动：列表摘要必须直接来自清单
    fresh = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    fresh._index_cache_path().unlink(missing_ok=True)
    rows = fresh.list_sessions(include_temp=True)
    assert [row.id for row in rows] == [session.id]
    assert rows[0].message_count == expected_count
    assert rows[0].usage.total_tokens == session.usage.total_tokens

    # 追加到活跃明文段后只扫尾部明文，同样不解压封存段
    SessionStore(sessions_dir, compression="gzip", seal_bytes=512).append_event(
        session.id,
        {"type": "message", "message": {"role": "user", "content": "封存后追加"}},
    )
    fresh2 = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    fresh2._index_cache_path().unlink(missing_ok=True)
    rows2 = fresh2.list_sessions(include_temp=True)
    assert rows2[0].message_count == expected_count + 1

    # 摘要版本不认识时回退全量扫描（此处恢复真实解压）
    monkeypatch.undo()
    manifest["summaries"]["session_index"]["v"] = 99
    manifest_path(sessions_dir, session.id).write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    fresh3 = SessionStore(sessions_dir, compression="gzip", seal_bytes=512)
    fresh3._index_cache_path().unlink(missing_ok=True)
    rows3 = fresh3.list_sessions(include_temp=True)
    assert rows3[0].message_count == expected_count + 1


def test_cli_compact_writes_usage_summary_and_cold_scan_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    segment_cache.clear()
    home = tmp_path / "home"
    monkeypatch.setenv("XSGENT_HOME", str(home))
    home.mkdir(parents=True)
    (home / "config.toml").write_text(
        '[storage]\ncompression = "gzip"\nseal_bytes = 512\nseal_hard_bytes = 512\n',
        encoding="utf-8",
    )
    sessions_dir = home / "sessions"
    store = SessionStore(sessions_dir)
    session = _fill_session(store, Path.cwd())
    expected_tokens = session.usage.total_tokens
    expected_messages = 2 * 8  # _fill_session 的 8 轮 user/assistant 消息

    # 先在压缩前算一次用量基准
    uo._MEM_CACHE.clear()
    uo._LOADED_PATHS.clear()
    before = build_usage_overview(SessionStore(sessions_dir), include_temp=True)["totals"]

    runner = CliRunner()
    result = runner.invoke(main, ["sessions", "compact", "--all", "--force"])
    assert result.exit_code == 0, result.output

    manifest = json.loads(manifest_path(sessions_dir, session.id).read_text(encoding="utf-8"))
    assert "session_index" in manifest["summaries"]
    usage_summary = manifest["summaries"]["usage_overview"]
    assert usage_summary["covered_bytes"] == manifest["sealed_bytes"]
    assert usage_summary["data"]["meta_loaded"] is True

    # 清空磁盘与内存缓存并禁止解压：冷用量扫描必须靠清单摘要完成
    cache_dir = home / "cache"
    if cache_dir.is_dir():
        for item in cache_dir.iterdir():
            if item.is_file():
                item.unlink()
    uo._MEM_CACHE.clear()
    uo._LOADED_PATHS.clear()

    def _forbid(self: Any, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("冷用量扫描不应解压封存段")

    monkeypatch.setattr(log_mod.LocalSessionLog, "_segment_plain", _forbid)
    after = build_usage_overview(SessionStore(sessions_dir), include_temp=True)["totals"]
    assert after["totalTokens"] == expected_tokens == before["totalTokens"]
    assert after["messages"] == expected_messages == before["messages"]

    # 封存后追加新事件（活跃明文段），摘要应续算而不回退全量扫描
    append_store = SessionStore(sessions_dir)
    append_store.append_event(
        session.id,
        {"type": "message", "message": {"role": "user", "content": "追加问题"}},
    )
    append_store.append_event(
        session.id,
        {
            "type": "usage",
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
        },
    )
    if cache_dir.is_dir():
        for item in cache_dir.iterdir():
            if item.is_file():
                item.unlink()
    uo._MEM_CACHE.clear()
    uo._LOADED_PATHS.clear()
    resumed = build_usage_overview(SessionStore(sessions_dir), include_temp=True)["totals"]
    assert resumed["totalTokens"] == expected_tokens + 120
    assert resumed["messages"] == expected_messages + 1


@pytest.mark.parametrize(
    "phase", ["before_intent", "after_intent", "before_commit", "after_commit"]
)
def test_decompress_interruption_preserves_log_and_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """Inject stops on both sides of the durable intent and rename commit point."""
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    session.append_message({"role": "user", "content": "tail after first segment"})
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    session.append_message({"role": "user", "content": "活跃段"})
    before = store.export_plaintext(session.id)
    durable = log_mod.write_file_durable
    replace = log_mod.os.replace

    def interrupted_write(path: Path, data: bytes, **kwargs: Any) -> None:
        if path.name.endswith(".decompress.json"):
            if phase == "before_intent":
                raise RuntimeError("injected interruption")
            durable(path, data, **kwargs)
            if phase == "after_intent":
                raise RuntimeError("injected interruption")
        else:
            durable(path, data, **kwargs)

    def interrupted_replace(source: Path, target: Path, **kwargs: Any) -> None:
        if Path(source).name.endswith(".decompress-stage"):
            if phase == "before_commit":
                raise RuntimeError("injected interruption")
            replace(source, target, **kwargs)
            if phase == "after_commit":
                raise RuntimeError("injected interruption")
        else:
            replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(log_mod, "write_file_durable", interrupted_write)
        patch.setattr(log_mod.os, "replace", interrupted_replace)
        with pytest.raises(RuntimeError, match="injected interruption"):
            store.decompress_session(session.id)

    fresh = SessionStore(directory, compression="gzip", seal_bytes=1024)
    assert fresh.export_plaintext(session.id) == before
    # A restart may append before retry; uncommitted staging must not overwrite it.
    fresh.load(session.id).append_message({"role": "user", "content": "after restart"})
    expected = fresh.export_plaintext(session.id)
    assert expected.startswith(before)
    assert fresh.decompress_session(session.id) == len(expected.encode())
    assert fresh.decompress_session(session.id) == len(expected.encode())
    assert fresh.export_plaintext(session.id) == expected
    assert fresh.verify_session(session.id) == []
    assert not (directory / session.id / "archive").exists()
    assert not list(directory.glob("*.decompress.json"))
    assert not list(directory.glob("*.decompress-stage"))


@pytest.mark.parametrize("failure", ["occupied", "partially_removed", "no_op"])
def test_decompress_cleanup_failure_is_not_success_and_never_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    expected = store.export_plaintext(session.id)
    archive = directory / session.id / "archive"

    def blocked_cleanup(path: Path, **kwargs: Any) -> None:
        assert Path(path) == archive
        if failure == "partially_removed":
            first = next(archive.glob("seg-*"), None)
            if first is not None:
                first.unlink()
        if failure != "no_op":
            raise PermissionError("synthetic occupied file")

    with monkeypatch.context() as patch:
        patch.setattr(log_mod.shutil, "rmtree", blocked_cleanup)
        with pytest.raises(SessionError, match="旧封存清理失败"):
            store.decompress_session(session.id)
        fresh = SessionStore(directory, compression="gzip", seal_bytes=1024)
        assert fresh.export_plaintext(session.id) == expected
        # Resealing must not reuse old archive while cleanup is blocked.
        with pytest.raises(SessionError, match="旧封存清理失败"):
            fresh.seal_if_needed(session.id, force=True)
    assert fresh.decompress_session(session.id) == len(expected.encode())
    assert fresh.export_plaintext(session.id) == expected
    assert not archive.exists()
    assert not list(directory.glob("*.decompress.json"))
    assert not list(directory.glob("*.decompress-stage"))
    assert fresh.seal_if_needed(session.id, force=True).status == "sealed"
    assert fresh.export_plaintext(session.id) == expected


@pytest.mark.parametrize("streaming", [False, True])
def test_decompress_reader_never_observes_mixed_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1024)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    session.append_message({"role": "user", "content": "active after seal"})
    before = store.export_plaintext(session.id)
    reader_started, release_reader, commit_entered = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    reader_result: list[str] = []
    errors: list[BaseException] = []
    reader_store = SessionStore(directory)
    real_read = log_mod.LocalSessionLog._segment_plain
    real_replace = log_mod.os.replace

    def blocked_read(self, *args, **kwargs):
        if self is reader_store._log:
            reader_started.set()
            if not release_reader.wait(5):
                raise TimeoutError("test reader barrier")
        return real_read(self, *args, **kwargs)

    def record_commit(source: Path, target: Path, **kwargs: Any) -> None:
        if Path(source).name.endswith(".decompress-stage"):
            commit_entered.set()
        real_replace(source, target, **kwargs)

    def read() -> None:
        try:
            if streaming:
                reader_result.append(
                    b"\n".join(reader_store.iter_lines(session.id)).decode("utf-8") + "\n"
                )
            else:
                reader_result.append(reader_store.export_plaintext(session.id))
        except BaseException as exc:
            errors.append(exc)

    def decompress() -> None:
        try:
            store.decompress_session(session.id)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(log_mod.LocalSessionLog, "_segment_plain", blocked_read)
    monkeypatch.setattr(log_mod.os, "replace", record_commit)
    worker = threading.Thread(target=read)
    writer = threading.Thread(target=decompress)
    worker.start()
    try:
        assert reader_started.wait(5)
        writer.start()
        assert not commit_entered.wait(0.1)
    finally:
        release_reader.set()
        worker.join(timeout=5)
        if writer.ident is not None:
            writer.join(timeout=5)
    assert not worker.is_alive() and not writer.is_alive()
    assert errors == []
    assert reader_result == [before]
    assert commit_entered.is_set()
    assert SessionStore(directory).export_plaintext(session.id) == before


def test_seal_multiple_bounded_segments_preserves_tail_and_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(log_mod, "SEAL_SEGMENT_TARGET_BYTES", 2048)
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1)
    session = _fill_session(store, tmp_path, turns=24, size=80)
    session.append_message({"role": "user", "content": "oversized " + "x" * 5000})
    plaintext = store.export_plaintext(session.id).encode()
    tail = b'{"partial":"' + b"p" * 4000
    active = store.path_for(session.id)
    with active.open("ab") as handle:
        handle.write(tail)
    active_read_bytes = Path.read_bytes

    def prohibit_full_active_read(path: Path) -> bytes:
        if path == active:
            raise AssertionError("seal must not read the full active file")
        return active_read_bytes(path)

    first_line_end = plaintext.index(b"\n") + 1
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", prohibit_full_active_read)
        result = store.seal_if_needed(
            session.id,
            force=True,
            extra_summaries={
                "synthetic": {"v": 1, "covered_bytes": first_line_end + 1, "data": {"x": 1}}
            },
        )
    assert result.status == "sealed"
    assert result.sealed_bytes == len(plaintext)
    assert result.active_bytes == len(tail)
    fresh = SessionStore(directory)
    assert fresh.export_plaintext(session.id).encode() == plaintext
    assert active.read_bytes() == tail
    assert fresh.logical_size(session.id) == len(plaintext) + len(tail)
    manifest = json.loads(manifest_path(directory, session.id).read_bytes())
    segments = manifest["segments"]
    assert len(segments) >= 5
    oversized = [item for item in segments if item["plain_bytes"] > 2048]
    assert len(oversized) == 1 and oversized[0]["events"] == 1
    assert manifest["summaries"]["synthetic"]["covered_bytes"] == first_line_end
    assert manifest["sealed_bytes"] == manifest["active_base"] == len(plaintext)


@pytest.mark.parametrize("phase", ["segment_write", "manifest_commit"])
def test_multi_segment_seal_interruption_retries_without_duplicate_or_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    monkeypatch.setattr(log_mod, "SEAL_SEGMENT_TARGET_BYTES", 2048)
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1)
    session = _fill_session(store, tmp_path, turns=16)
    before = store.export_plaintext(session.id)
    original_write = log_mod.write_file_durable
    original_save = log_mod.save_manifest

    def interrupt_segment(path: Path, data: bytes, **kwargs: Any) -> None:
        if phase == "segment_write" and path.name.startswith("seg-000002"):
            raise RuntimeError("synthetic interrupted write")
        original_write(path, data, **kwargs)

    def interrupt_manifest(directory: Path, sid: str, manifest: Any) -> None:
        if phase == "manifest_commit" and manifest.has_pending_trim:
            original_save(directory, sid, manifest)
            raise RuntimeError("synthetic interrupted write")
        original_save(directory, sid, manifest)

    with monkeypatch.context() as patch:
        patch.setattr(log_mod, "write_file_durable", interrupt_segment)
        patch.setattr(log_mod, "save_manifest", interrupt_manifest)
        with pytest.raises(RuntimeError, match="synthetic interrupted write"):
            store.seal_if_needed(session.id, force=True)
    fresh = SessionStore(directory, compression="gzip", seal_bytes=1)
    assert fresh.export_plaintext(session.id) == before
    fresh.load(session.id).append_message({"role": "user", "content": "after failure"})
    expected = fresh.export_plaintext(session.id)
    assert fresh.seal_if_needed(session.id, force=True).status == "sealed"
    assert fresh.export_plaintext(session.id) == expected
    manifest = json.loads(manifest_path(directory, session.id).read_bytes())
    archive = directory / session.id / "archive"
    assert {path.name for path in archive.glob("seg-*")} == {
        item["file"] for item in manifest["segments"]
    }
    assert fresh.verify_session(session.id) == []


def test_prepared_decompression_seal_waits_for_stream_without_blocking_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1)
    session = _fill_session(store, tmp_path)
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    replace = log_mod.os.replace

    def fail_commit(source: Path, target: Path, **kwargs: Any) -> None:
        if Path(source).name.endswith(".decompress-stage"):
            raise RuntimeError("before commit")
        replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(log_mod.os, "replace", fail_commit)
        with pytest.raises(RuntimeError, match="before commit"):
            store.decompress_session(session.id)
    fresh = SessionStore(directory, compression="gzip", seal_bytes=1)
    loaded = fresh.load(session.id)
    lines = fresh.iter_lines(session.id)
    try:
        first = next(lines)
        assert store.seal_if_needed(session.id, force=True, blocking=False).status == "busy"
        assert (directory / f"{session.id}.decompress.json").exists()
        # Append does not need the reader-guard lock, even on Windows.
        loaded.append_message({"role": "user", "content": "append during reader"})
        data = b"\n".join([first, *lines]).decode() + "\n"
    finally:
        lines.close()  # type: ignore[attr-defined]
    assert "append during reader" in data
    assert fresh.seal_if_needed(session.id, force=True).status == "sealed"
    assert fresh.export_plaintext(session.id) == data
    assert not (directory / f"{session.id}.decompress.json").exists()
    assert not (directory / f"{session.id}.decompress-stage").exists()
