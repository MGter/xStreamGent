"""验证 Web E2E 夹具（tests/_web_e2e_support.py）本身在无浏览器环境下的确定性行为。"""

from __future__ import annotations

import asyncio
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from _web_e2e_support import LiveWebE2EServer, ScriptedStep, make_tool_call


def test_live_web_e2e_server_starts_serves_401_and_shuts_down_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    server = LiveWebE2EServer(tmp_path, token="unit-token")
    server.start()
    try:
        assert server.port > 0
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{server.base_url}/", timeout=5)
        assert exc_info.value.code == 401
    finally:
        server.stop()


def test_scripted_e2e_llm_streams_chunks_and_tool_calls() -> None:
    from _web_e2e_support import ScriptedE2ELLM

    from xsgent.llm import TextDelta, TurnComplete

    def script(_messages: list[dict[str, Any]], idx: int) -> ScriptedStep:
        if idx == 0:
            return ScriptedStep(
                chunks=("part1-", "part2"),
                tool_calls=(make_tool_call("c1", "read_file", {"path": "a.txt"}),),
                chunk_delay_s=0.0,
            )
        return ScriptedStep(chunks=("done",), chunk_delay_s=0.0)

    llm = ScriptedE2ELLM(script)

    async def _collect() -> tuple[list[str], list[str]]:
        texts: list[str] = []
        calls: list[str] = []
        async for ev in llm.stream_turn([{"role": "user", "content": "hi"}]):
            if isinstance(ev, TextDelta):
                texts.append(ev.text)
            elif isinstance(ev, TurnComplete):
                calls.extend(tc.id for tc in ev.turn.tool_calls)
        return texts, calls

    texts, calls = asyncio.run(_collect())
    assert texts == ["part1-", "part2"]
    assert calls == ["c1"]
