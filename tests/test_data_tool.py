from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import data_tool
from xsgent.agent.tools import ToolError, ToolRegistry


async def analyze(root: Path, data: str, **kwargs: Any) -> dict[str, Any]:
    (root / "input").write_text(data, encoding="utf-8")
    registry = ToolRegistry(root)
    data_tool.register_data_tool(registry)
    tool = registry.get("data_analyze")
    assert tool and tool.read_only
    result = await registry.execute("data_analyze", json.dumps({"path": "input", **kwargs}))
    assert len(result) <= data_tool.READ_OUTPUT_CHARS
    return json.loads(result)


def test_frozen_regex_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟冻结入口分发，在独立进程执行真实 helper，避免修改 pytest 的资源限制。"""
    run = subprocess.run
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    def dispatch(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv == [sys.executable, "--regex-helper"]
        assert kwargs["timeout"] == data_tool.REGEX_SECONDS
        code = "from xsgent.agent.data_tool import run_regex_helper; sys.exit(run_regex_helper())"
        return run([sys.executable, "-c", "import sys; " + code], **kwargs)

    monkeypatch.setattr(subprocess, "run", dispatch)
    args = data_tool.DataAnalyzeArgs.model_validate(
        {"path": "input", "format": "text", "extract_regex": r"值=(?P<n>\d+)"}
    )
    assert list(data_tool._rows("跳过\n值=42\r\n", args)) == [{"n": "42"}]


async def test_filter_before_dedup_and_group(tmp_path: Path) -> None:
    data = "\n".join(
        json.dumps(dict(id=i, kind=k, n=n))
        for i, k, n in [(1, "x", 0), (1, "a", 2), (1, "b", 99), (2, "a", 4), (3, "b", 6)]
    )
    out = await analyze(
        tmp_path,
        data,
        filters={"kind": ["a", "b"]},
        deduplicate_by="id",
        group_by=["kind"],
        include_duplicates=True,
        aggregate={"n": ["sum", "mean", "p50", "min", "max"]},
    )
    assert (out["total"], out["matched"], out["count"], out["duplicate_count"]) == (5, 4, 3, 1)
    assert out["duplicates"] == [{"key": {"id": 1}, "count": 2}]
    assert out["group_count"] == 2
    assert out["groups"][0] == {
        "key": {"kind": "a"},
        "count": 2,
        "aggregate": {"n": {"sum": 6, "mean": 3, "p50": 3, "min": 2, "max": 4}},
    }


async def test_csv_time_and_numeric_strings(tmp_path: Path) -> None:
    early = "2025-02-01T08:00:00+08:00"
    late = "2025-02-01T01:00:00Z"
    out = await analyze(
        tmp_path,
        f"\ufefftime,n\n{late},2\n{early},10",
        format="csv",
        aggregate={"time": ["min", "max"], "n": "max"},
    )
    assert out["groups"][0]["aggregate"] == {"time": {"min": early, "max": late}, "n": {"max": 10}}


async def test_text_regex(tmp_path: Path) -> None:
    out = await analyze(
        tmp_path,
        "skip\nms=4\nms=6",
        format="text",
        extract_regex=r"ms=(?P<ms>\d+)",
        aggregate={"ms": "median"},
    )
    assert out["count"] == 2
    assert out["groups"][0]["aggregate"]["ms"] == {"median": 5}


async def test_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(data_tool, "REGEX_SECONDS", 0.2)
    with pytest.raises(ToolError, match="超时"):
        await analyze(tmp_path, "a" * 100 + "!", format="text", extract_regex=r"(?P<x>(a+)+)$")


async def test_limits(tmp_path: Path) -> None:
    out = await analyze(tmp_path, "x" * 50000, format="text", group_by="line")
    assert out["truncated"] and out["count"] == 1
    with pytest.raises(ToolError, match="文件过大"):
        await analyze(tmp_path, "x" * (data_tool.MAX_BYTES + 1), format="text")


@pytest.mark.parametrize(
    ("data", "options"),
    [
        ("[]", {}),
        ("a,b\n1", {"format": "csv"}),
        ("x", {"format": "text", "extract_regex": "x"}),
        ("{}", {"aggregate": {"n": "p101"}}),
        ('{"x":"oops"}', {"aggregate": {"x": "sum"}}),
    ],
)
async def test_bad_input(tmp_path: Path, data: str, options: dict[str, Any]) -> None:
    with pytest.raises(ToolError):
        await analyze(tmp_path, data, **options)


async def test_workspace_boundary(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "outside").write_text("{}", encoding="utf-8")
    with pytest.raises(ToolError):
        await analyze(root, "{}", path="../outside")
