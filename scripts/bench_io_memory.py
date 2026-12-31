#!/usr/bin/env python3
"""离线合成基准：测量流式 JSONL 读取、脱敏吞吐与事件循环抖动。

用法::

    uv run python scripts/bench_io_memory.py
    uv run python scripts/bench_io_memory.py --rows 20000 --redact-iters 2000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
import tracemalloc
from pathlib import Path

from xsgent.app.audit.events import correlate_runtime_log, iter_jsonl
from xsgent.redact_engine import (
    CustomTermRule,
    RedactionPolicySnapshot,
    RedactionScope,
    redact,
)


def bench_jsonl_streaming(rows: int) -> dict[str, float | int]:
    """生成合成 JSONL 审计与运行日志，测量流式迭代与关联耗时和峰值堆内存。"""
    with tempfile.TemporaryDirectory(prefix="xsgent_bench_") as tmp:
        root = Path(tmp)
        audit_path = root / "audit.jsonl"
        log_dir = root / "logs"
        log_dir.mkdir()
        runtime_path = log_dir / "xsgent.log"

        with audit_path.open("w", encoding="utf-8") as af:
            for i in range(rows):
                rec = {
                    "seq": i,
                    "type": "tool_call" if i % 3 else "llm_turn",
                    "session_id": f"sess-{i % 16:02d}",
                    "request_id": f"req-{i:06d}",
                    "payload": "x" * 120,
                }
                af.write(json.dumps(rec, separators=(",", ":")) + "\n")

        with runtime_path.open("w", encoding="utf-8") as rf:
            for i in range(rows):
                sid = f"sess-{i % 16:02d}"
                rf.write(
                    f"2026-12-30 12:00:00 INFO 回合结束 session={sid} "
                    f"耗时{(10 + (i % 50)) / 1000:.3f}s\n"
                )

        tracemalloc.start()
        t0 = time.perf_counter()
        counted = sum(1 for _ in iter_jsonl(audit_path))
        t_iter = (time.perf_counter() - t0) * 1000.0
        _, peak_iter = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        tracemalloc.start()
        t1 = time.perf_counter()
        correlated = correlate_runtime_log("sess-00", log_dir=log_dir)
        t_corr = (time.perf_counter() - t1) * 1000.0
        _, peak_corr = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        assert counted == rows, "基准输入未被解析"
        assert len(correlated["turns_ms"]) == (rows + 15) // 16, "关联日志未被实际解析"

        def eager_count() -> int:
            return sum(
                isinstance(obj, dict) and "type" in obj
                for raw in audit_path.read_text(encoding="utf-8").splitlines()
                for obj in (json.loads(raw),)
            )

        tracemalloc.start()
        t2 = time.perf_counter()
        assert eager_count() == counted
        t_eager = (time.perf_counter() - t2) * 1000.0
        _, peak_eager = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return {
            "eager_ms": round(t_eager, 2),
            "eager_peak_mib": round(peak_eager / (1024 * 1024), 2),
            "rows": rows,
            "counted": counted,
            "iter_ms": round(t_iter, 2),
            "iter_peak_mib": round(peak_iter / (1024 * 1024), 2),
            "correlated_turns": len(correlated.get("turns_ms", [])),
            "correlate_ms": round(t_corr, 2),
            "correlate_peak_mib": round(peak_corr / (1024 * 1024), 2),
        }


def bench_redact_hotpath(iters: int) -> dict[str, float | int]:
    """测量 redact() 在重复路径/标题/自定义词脱敏下的吞吐量。"""
    policy = RedactionPolicySnapshot(
        profile="strict",
        custom_terms=(
            CustomTermRule(term="internal-secret-token"),
            CustomTermRule(term="corp-gateway-prod"),
        ),
        project_titles=("DemoRepo", "ProjectAlpha"),
        workspaces=("/home/dev/workspaces/demo-repo", "/tmp/sandbox/project-alpha"),
    )
    scope = RedactionScope(
        scope_id="bench-scope",
        key=b"0123456789abcdef0123456789abcdef",
    )
    sample = (
        "Reading /home/dev/workspaces/demo-repo/src/main.py for DemoRepo "
        "using internal-secret-token via corp-gateway-prod (user@example.com)."
    )
    # 预热正则缓存
    assert redact(sample, policy_snapshot=policy, scope=scope).text != sample

    t0 = time.perf_counter()
    for _ in range(iters):
        redact(sample, policy_snapshot=policy, scope=scope)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ops_per_sec = iters / (elapsed_ms / 1000.0) if elapsed_ms > 0 else 0.0
    return {
        "iters": iters,
        "elapsed_ms": round(elapsed_ms, 2),
        "ops_per_sec": round(ops_per_sec, 1),
    }


async def _measure_event_loop_jitter(io_bytes: int = 4 * 1024 * 1024) -> dict[str, float]:
    """测量 asyncio.to_thread 大文件读写期间的事件循环心跳最大抖动。"""
    max_jitter_ms = 0.0
    stop = False

    async def _ticker() -> None:
        nonlocal max_jitter_ms
        interval = 0.01
        while not stop:
            t0 = time.perf_counter()
            await asyncio.sleep(interval)
            jitter = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
            if jitter > max_jitter_ms:
                max_jitter_ms = jitter

    def _sync_io_burst(path: Path) -> int:
        chunk = b"0123456789abcdef" * 4096
        written = 0
        with path.open("wb") as f:
            while written < io_bytes:
                f.write(chunk)
                written += len(chunk)
        return len(path.read_bytes())

    with tempfile.TemporaryDirectory(prefix="xsgent_jitter_") as tmp:
        target = Path(tmp) / "burst.bin"
        task = asyncio.create_task(_ticker())
        await asyncio.sleep(0)
        t0 = time.perf_counter()
        size = await asyncio.to_thread(_sync_io_burst, target)
        io_ms = (time.perf_counter() - t0) * 1000.0
        stop = True
        await task
        return {
            "io_mib": round(size / (1024 * 1024), 2),
            "io_ms": round(io_ms, 2),
            "max_loop_jitter_ms": round(max_jitter_ms, 2),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="xStreamGent 离线 I/O 与内存基准")
    parser.add_argument("--rows", type=int, default=100_000, help="合成 JSONL 行数（默认 100000）")
    parser.add_argument(
        "--redact-iters",
        type=int,
        default=5_000,
        help="redact() 循环次数（默认 5000）",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    args = parser.parse_args()

    results = {
        "jsonl_streaming": bench_jsonl_streaming(args.rows),
        "redact_hotpath": bench_redact_hotpath(args.redact_iters),
        "event_loop_jitter": asyncio.run(_measure_event_loop_jitter()),
    }
    if args.as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return

    js = results["jsonl_streaming"]
    rd = results["redact_hotpath"]
    el = results["event_loop_jitter"]
    print(
        f"[JSONL Streaming] rows={js['rows']} iter={js['iter_ms']}ms "
        f"(peak {js['iter_peak_mib']} MiB) | correlate={js['correlate_ms']}ms "
        f"(peak {js['correlate_peak_mib']} MiB, turns={js['correlated_turns']})"
    )
    print(
        f"[Redact Hotpath]  iters={rd['iters']} elapsed={rd['elapsed_ms']}ms "
        f"throughput={rd['ops_per_sec']} ops/s"
    )
    print(
        f"[Event Loop]      io={el['io_mib']} MiB in {el['io_ms']}ms "
        f"| max_jitter={el['max_loop_jitter_ms']}ms"
    )


if __name__ == "__main__":
    main()
