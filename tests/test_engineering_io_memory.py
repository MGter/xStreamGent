"""Batch 1 regression tests: streaming JSONL/log readers and bounded CRLF sniffing."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from xsgent.app.audit.events import correlate_runtime_log, iter_jsonl, read_jsonl
from xsgent.web.ops.files import _detect_crlf


def test_iter_jsonl_and_read_jsonl_skip_blank_and_corrupt_lines(tmp_path: Path) -> None:
    p = tmp_path / "events.jsonl"
    p.write_text(
        "\n".join(
            [
                "",
                json.dumps({"type": "meta", "id": "s1"}),
                "{corrupt-json",
                json.dumps({"no_type": True}),
                json.dumps({"type": "turn/ended", "ms": 42}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    streamed = list(iter_jsonl(p))
    assert len(streamed) == 2
    assert streamed[0]["type"] == "meta"
    assert streamed[1]["type"] == "turn/ended"
    assert read_jsonl(p) == streamed


def test_correlate_runtime_log_streams_matching_session(tmp_path: Path) -> None:
    log = tmp_path / "xsgent.log"
    log.write_text(
        "\n".join(
            [
                "2026-12-30 INFO 回合结束 session=other 耗时9.9s",
                "2026-12-30 INFO 回合结束 session=s-target 耗时1.25s",
                "2026-12-30 INFO 模型回复 session=s-target 耗时0.40s",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res = correlate_runtime_log("s-target", log_dir=tmp_path)
    assert res["source"] == "xsgent.log"
    assert res["turns_ms"] == [1250]
    assert res["llm_ms"] == [400]


def test_detect_crlf_handles_chunk_boundary_and_lf_only(tmp_path: Path) -> None:
    lf_file = tmp_path / "lf.txt"
    lf_file.write_bytes(b"line1\nline2\nline3\n")
    assert _detect_crlf(lf_file, chunk_size=4) is False

    crlf_file = tmp_path / "crlf.txt"
    # Place \r at byte 3 and \n at byte 4 so it crosses chunk_size=4 boundary
    crlf_file.write_bytes(b"abc\r\ndef\n")
    assert _detect_crlf(crlf_file, chunk_size=4) is True

    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert _detect_crlf(empty, chunk_size=4) is False


def test_usage_cache_evicts_least_recently_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import OrderedDict

    from xsgent.app.view import usage_overview as uo

    monkeypatch.setattr(uo, "_MEM_CACHE_MAX_PATHS", 2)
    monkeypatch.setattr(uo, "_MEM_CACHE", OrderedDict())
    monkeypatch.setattr(uo, "_LOADED_PATHS", set())
    a, b, c = (tmp_path / name for name in ("a.json", "b.json", "c.json"))
    uo._load_cache(a)
    uo._load_cache(b)
    uo._load_cache(a)
    uo._load_cache(c)
    assert list(uo._MEM_CACHE) == [a, c]
    assert {a, c} == uo._LOADED_PATHS
    b.write_text(json.dumps({"v": uo._CACHE_VERSION, "entries": {"s": {"n": 1}}}))
    assert uo._load_cache(b) == {"s": {"n": 1}}
    assert list(uo._MEM_CACHE) == [c, b]

def test_offline_benchmark_has_real_matching_rows() -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "bench_io_memory.py"
    result = subprocess.run(
        [sys.executable, str(script), "--rows", "33", "--redact-iters", "1", "--json"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    data = json.loads(result.stdout)
    assert data["jsonl_streaming"]["counted"] == 33
    assert data["jsonl_streaming"]["correlated_turns"] == 3
    assert data["redact_hotpath"]["iters"] == 1
