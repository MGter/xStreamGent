"""设计 0030 A6（P0-3）：可续读内容预算、长行列偏移与跨页版本核验。"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from xsgent.agent import tools
from xsgent.agent.read_budget import READ_BUDGET_SOFT_CHARS, outline_for
from xsgent.agent.telemetry import ToolExecMeta
from xsgent.agent.tools import (
    FileStateTracker,
    ReadFileArgs,
    ToolContext,
    ToolError,
    build_default_registry,
)


def _ctx(
    root: Path, *, mode: str = "enforce", tracker: FileStateTracker | None = None
) -> ToolContext:
    telemetry = ToolExecMeta()
    return ToolContext(
        root=root.resolve(),
        confine=True,
        files=tracker or FileStateTracker(),
        read_budget_mode=mode,
        telemetry=telemetry,
    )


async def test_soft_budget_10000_includes_linenos_and_continuation(tmp_path: Path) -> None:
    """未指定范围的长文件按 10000 字符软预算分页，含行号与续读提示。"""
    path = tmp_path / "many.txt"
    path.write_text("\n".join(f"line-{i:04d} " + "x" * 40 for i in range(400)), encoding="utf-8")
    ctx = _ctx(tmp_path)
    result = await tools._read_file(ReadFileArgs(path="many.txt"), ctx)
    assert len(result) <= READ_BUDGET_SOFT_CHARS
    assert "继续读取请传 offset=" in result
    assert "版本 " in result
    meta = ctx.telemetry.read_meta if ctx.telemetry is not None else None
    assert meta is not None
    assert meta["soft_limited"] is True and meta["soft_budget_chars"] == READ_BUDGET_SOFT_CHARS
    assert meta["range_start"] == 1 and meta["range_end"] < 400
    assert meta["next_line"] == meta["range_end"] + 1
    assert meta["delivered_chars"] == len(result)
    assert meta["truncated"] is True

    # 显式范围同样受软预算约束
    ctx2 = _ctx(tmp_path)
    r2 = await tools._read_file(ReadFileArgs(path="many.txt", offset=1, limit=200), ctx2)
    meta2 = ctx2.telemetry.read_meta if ctx2.telemetry is not None else None
    assert meta2 is not None and meta2["read_kind"] == "range"
    assert len(r2) <= READ_BUDGET_SOFT_CHARS and meta2["truncated"] is True


async def test_long_line_column_continuation_loses_no_chars(tmp_path: Path) -> None:
    """长行跨页按列偏移续读，拼接后与原行逐字一致。"""
    original = "".join(chr(ord("a") + i % 26) for i in range(4500))
    path = tmp_path / "long.txt"
    path.write_text(original + "\nsecond\n", encoding="utf-8")
    tracker = FileStateTracker()
    chunks: list[str] = []
    offset, column = 1, 1
    pages = 0
    while True:
        pages += 1
        ctx = _ctx(tmp_path, tracker=tracker)
        result = await tools._read_file(
            ReadFileArgs(path="long.txt", offset=offset, limit=1, column=column), ctx
        )
        meta = ctx.telemetry.read_meta if ctx.telemetry is not None else None
        assert meta is not None
        first_line = result.splitlines()[0]
        body = first_line.split("\t", 1)[1]
        body = body.split("…[本行共", 1)[0]
        if meta["range_start"] == 1 and first_line.strip().startswith("1"):
            chunks.append(body)
        if meta["next_line"] is None:
            break
        if meta["next_column"] and meta["next_column"] > 1:
            offset, column = meta["next_line"], meta["next_column"]
        else:
            break
        if pages > 10:
            raise AssertionError("长行列续读未收敛")
    assert "".join(chunks) == original
    assert pages == 3
    entries = tracker.snapshot(root=tmp_path)
    assert entries and entries[0].partial is True
    assert entries[0].ranges == ((1, 1),)


async def test_page_version_change_rejects_stitching(tmp_path: Path) -> None:
    """跨页版本变化（含相同时间戳不同内容）拒绝拼接；从第一页重读可恢复。"""
    path = tmp_path / "f.txt"
    path.write_text("\n".join(f"row-{i}" for i in range(30)), encoding="utf-8")
    tracker = FileStateTracker()
    ctx = _ctx(tmp_path, tracker=tracker)
    first = await tools._read_file(ReadFileArgs(path="f.txt", limit=5), ctx)
    assert "继续读取请传 offset=6" in first
    # 文件被另一写者修改（版本变化），续读被拒
    path.write_text("\n".join(f"changed-{i}" for i in range(30)), encoding="utf-8")
    with pytest.raises(ToolError, match="分页之间发生变化"):
        await tools._read_file(
            ReadFileArgs(path="f.txt", offset=6, limit=5), _ctx(tmp_path, tracker=tracker)
        )
    # 相同时间戳不同内容同样拒绝拼接
    st = path.stat()
    path.write_text("\n".join(f"ROW-{i}" for i in range(30)), encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(ToolError, match="分页之间发生变化"):
        await tools._read_file(
            ReadFileArgs(path="f.txt", offset=6, limit=5), _ctx(tmp_path, tracker=tracker)
        )
    # 从第一页重新读取可恢复并更新版本
    fresh = await tools._read_file(
        ReadFileArgs(path="f.txt", limit=5), _ctx(tmp_path, tracker=tracker)
    )
    assert "ROW-0" in fresh


async def test_soft_budget_cannot_bypass_hard_cap_or_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """软预算不能绕过原有字符/Token 硬上限与沙箱路径约束。"""
    path = tmp_path / "many.txt"
    path.write_text("\n".join("y" * 60 for _ in range(200)), encoding="utf-8")
    monkeypatch.setattr(tools, "READ_OUTPUT_CHARS", 1000)
    ctx = _ctx(tmp_path)
    result = await tools._read_file(ReadFileArgs(path="many.txt"), ctx)
    assert len(result) <= 1200
    assert "继续读取请传 offset=" in result
    meta = ctx.telemetry.read_meta if ctx.telemetry is not None else None
    assert meta is not None and meta["delivered_chars"] == len(result)
    # 沙箱：工作区外文件仍被 fence 拒绝
    outside = tmp_path.parent / "outside-read-budget.txt"
    outside.write_text("secret\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    registry.context = registry.context.__class__(
        **{**registry.context.__dict__, "read_budget_mode": "enforce"}
    )
    with pytest.raises(ToolError):
        await registry.execute("read_file", '{"path": "../outside-read-budget.txt"}')


async def test_outline_only_for_truncated_and_markdown_or_parser(tmp_path: Path) -> None:
    """Markdown 优先章节目录；无解析器文本回退普通分页；提前截断不授予整文件已读。"""
    md = tmp_path / "doc.md"
    body = "\n".join(
        [f"# Title {i}\n\n" + "\n".join("content line " * 4 for _ in range(20)) for i in range(4)]
    )
    md.write_text(body + "\n" + "z" * 12000, encoding="utf-8")
    assert "[大纲·Markdown 章节]" in outline_for(md, md.read_text(encoding="utf-8"))
    ctx = _ctx(tmp_path)
    result = await tools._read_file(ReadFileArgs(path="doc.md"), ctx)
    assert result.startswith("[大纲·Markdown 章节]")
    assert "Title 0" in result and "Title 3" in result
    meta = ctx.telemetry.read_meta if ctx.telemetry is not None else None
    assert meta is not None and meta["outline_included"] is True
    entries = ctx.files.snapshot(root=tmp_path) if ctx.files is not None else []
    assert entries and entries[0].partial is True

    plain = tmp_path / "plain.txt"
    plain.write_text("\n".join("p" * 50 for _ in range(400)), encoding="utf-8")
    assert outline_for(plain, plain.read_text(encoding="utf-8")) == ""
    ctx2 = _ctx(tmp_path)
    result2 = await tools._read_file(ReadFileArgs(path="plain.txt"), ctx2)
    assert not result2.startswith("[大纲]")
    meta2 = ctx2.telemetry.read_meta if ctx2.telemetry is not None else None
    assert meta2 is not None and meta2["outline_included"] is False


async def test_observe_mode_keeps_output_and_emits_would_metrics(tmp_path: Path) -> None:
    """observe 不改变输出，仅记录本应软预算截断的观测字段。"""
    path = tmp_path / "many.txt"
    path.write_text("\n".join("q" * 60 for _ in range(400)), encoding="utf-8")
    ctx = _ctx(tmp_path, mode="observe")
    result = await tools._read_file(ReadFileArgs(path="many.txt"), ctx)
    meta = ctx.telemetry.read_meta if ctx.telemetry is not None else None
    assert meta is not None
    assert meta["budget_mode"] == "observe" and meta["soft_limited"] is True
    assert "offset=" in result
    # 旧输出格式（40k 硬上限内尽量多给），与 enforce 不同
    ctx2 = _ctx(tmp_path, mode="enforce")
    result2 = await tools._read_file(ReadFileArgs(path="many.txt"), ctx2)
    assert len(result) > len(result2)
    assert len(result2) <= READ_BUDGET_SOFT_CHARS


def test_parse_continuation_hint_pattern() -> None:
    assert re.search(r"column=(\d+)", "续读请传 offset=1 column=2001")
