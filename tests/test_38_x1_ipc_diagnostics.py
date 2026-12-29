"""0038 38-X1 回归测试：agent/ipc.py 异常分类、不可序列化响应回退、日志脱敏与取消传播。"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent.branch.models import BranchControlError
from xsgent.agent.ipc import SessionIpcServer


class _FakeReader:
    def __init__(self, payload: bytes | BaseException) -> None:
        self._payload = payload

    async def readline(self) -> bytes:
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class _FakeWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False
        self.waited = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.waited = True


@pytest.mark.asyncio
async def test_38_x1_empty_eof_and_malformed_requests(tmp_path: Path) -> None:
    async def _handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {}}

    srv = SessionIpcServer(tmp_path / "test.sock", _handler)

    # 1. Empty EOF -> no response, writer closed
    w_eof = _FakeWriter()
    await srv._serve_client(_FakeReader(b""), w_eof)  # type: ignore[arg-type]
    assert bytes(w_eof.buffer) == b""
    assert w_eof.closed and w_eof.waited

    # 2. Invalid UTF-8 -> INTERNAL_ERROR envelope
    w_utf8 = _FakeWriter()
    await srv._serve_client(_FakeReader(b"\xff\xfe\n"), w_utf8)  # type: ignore[arg-type]
    resp = json.loads(w_utf8.buffer.decode("utf-8"))
    assert resp["ok"] is False
    assert resp["error"]["code"] == "INTERNAL_ERROR"
    assert w_utf8.closed and w_utf8.waited

    # 3. Malformed JSON -> INTERNAL_ERROR envelope
    w_json = _FakeWriter()
    await srv._serve_client(_FakeReader(b"{bad json\n"), w_json)  # type: ignore[arg-type]
    resp_json = json.loads(w_json.buffer.decode("utf-8"))
    assert resp_json["ok"] is False
    assert resp_json["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_38_x1_handler_known_and_unknown_errors_do_not_leak_args(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _handler(op: str, _args: dict[str, Any]) -> dict[str, Any]:
        if op == "known":
            raise BranchControlError("NOT_FOUND", "branch missing")
        raise RuntimeError("boom")

    srv = SessionIpcServer(tmp_path / "test.sock", _handler)

    # Known BranchControlError preserves its envelope code
    w_known = _FakeWriter()
    req_known = (
        json.dumps({"op": "known", "args": {"secret": "TOP_SECRET"}}).encode("utf-8") + b"\n"
    )
    await srv._serve_client(_FakeReader(req_known), w_known)  # type: ignore[arg-type]
    resp_known = json.loads(w_known.buffer.decode("utf-8"))
    assert resp_known["ok"] is False
    assert resp_known["error"]["code"] == "NOT_FOUND"

    # Unknown RuntimeError logs warning with op & err type, without leaking args
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="xsgent.agent.ipc"):
        w_unk = _FakeWriter()
        req_unk = (
            json.dumps({"op": "branch.send", "args": {"token": "SUPER_SECRET_TOKEN"}}).encode(
                "utf-8"
            )
            + b"\n"
        )
        await srv._serve_client(_FakeReader(req_unk), w_unk)  # type: ignore[arg-type]
    resp_unk = json.loads(w_unk.buffer.decode("utf-8"))
    assert resp_unk["ok"] is False
    assert resp_unk["error"]["code"] == "INTERNAL_ERROR"
    assert "branch.send" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "SUPER_SECRET_TOKEN" not in caplog.text


@pytest.mark.asyncio
async def test_38_x1_non_serializable_response_falls_back_to_error_envelope(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {"unserializable": object()}}

    srv = SessionIpcServer(tmp_path / "test.sock", _handler)
    w = _FakeWriter()
    req = json.dumps({"op": "branch.status", "args": {}}).encode("utf-8") + b"\n"
    with caplog.at_level(logging.WARNING, logger="xsgent.agent.ipc"):
        await srv._serve_client(_FakeReader(req), w)  # type: ignore[arg-type]

    resp = json.loads(w.buffer.decode("utf-8"))
    assert resp["ok"] is False
    assert resp["error"]["code"] == "INTERNAL_ERROR"
    assert "TypeError" in resp["error"]["message"]
    assert "branch.status" in caplog.text
    assert w.closed and w.waited


@pytest.mark.asyncio
async def test_38_x1_timeout_and_cancellation_semantics(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {}}

    srv = SessionIpcServer(tmp_path / "test.sock", _handler)

    # Read timeout closes cleanly without warning
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="xsgent.agent.ipc"):
        w_to = _FakeWriter()
        await srv._serve_client(_FakeReader(TimeoutError()), w_to)  # type: ignore[arg-type]
    assert w_to.closed and w_to.waited
    assert caplog.text == ""

    # CancelledError propagates and still closes writer in finally
    w_cancel = _FakeWriter()
    with pytest.raises(asyncio.CancelledError):
        await srv._serve_client(
            _FakeReader(asyncio.CancelledError()),  # type: ignore[arg-type]
            w_cancel,  # type: ignore[arg-type]
        )
    assert w_cancel.closed and w_cancel.waited


@pytest.mark.asyncio
async def test_unknown_operation_is_never_logged_verbatim(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("synthetic failure")

    srv = SessionIpcServer(tmp_path / "test.sock", handler)
    writer = _FakeWriter()
    raw = json.dumps({"op": "synthetic_token\nforged-log", "args": {}}).encode() + b"\n"
    with caplog.at_level(logging.WARNING):
        await srv._serve_client(_FakeReader(raw), writer)  # type: ignore[arg-type]
    assert "<unknown>" in caplog.text
    assert "synthetic_token" not in caplog.text
    assert "forged-log" not in caplog.text


@pytest.mark.asyncio
async def test_drain_failure_does_not_write_second_response(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class DrainFailure(_FakeWriter):
        async def drain(self) -> None:
            raise RuntimeError("synthetic private diagnostic")

    async def handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {}}

    srv = SessionIpcServer(tmp_path / "test.sock", handler)
    writer = DrainFailure()
    with caplog.at_level(logging.WARNING):
        await srv._serve_client(
            cast(asyncio.StreamReader, _FakeReader(b'{"op":"branch.status"}\n')),
            cast(asyncio.StreamWriter, writer),
        )
    assert len(writer.buffer.splitlines()) == 1
    assert "RuntimeError" in caplog.text
    assert "synthetic private diagnostic" not in caplog.text
    assert writer.closed and writer.waited


@pytest.mark.asyncio
async def test_pipe_response_fallback_and_future_cleanup(tmp_path: Path) -> None:
    class FakePipe:
        def __init__(self) -> None:
            self.responses: list[bytes] = []
            self.closed = False

        def poll(self, _timeout: float) -> bool:
            return True

        def recv_bytes(self, _maxlen: int) -> bytes:
            return b'{"op":"branch.status"}'

        def send_bytes(self, data: bytes) -> None:
            self.responses.append(data)

        def close(self) -> None:
            self.closed = True

    async def handler(_op: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {"unserializable": object()}}

    srv = SessionIpcServer(tmp_path / "test.pipe", handler)
    pipe = FakePipe()
    await asyncio.to_thread(
        srv._handle_pipe_conn, pipe, asyncio.get_running_loop(), threading.Event()
    )
    assert pipe.closed and not srv._pipe_futures
    assert len(pipe.responses) == 1
    response = json.loads(pipe.responses[0])
    assert response["ok"] is False
    assert response["error"]["code"] == "INTERNAL_ERROR"
