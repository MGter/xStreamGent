"""W03（XP-03/04）跨平台文本编码、换行保真与流式输出解码测试（AT-01 / AT-02 / AT-09）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from xsgent.agent.background import Job, JobManager
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.text_codec import (
    StreamOutputDecoder,
    decode_text_bytes,
    detect_bom,
    detect_newline_profile,
    encode_text_bytes,
    normalize_write_content,
)
from xsgent.agent.tools import (
    EditFileArgs,
    FileEdit,
    MultiEditArgs,
    ReadFileArgs,
    ToolContext,
    WriteFileArgs,
    _edit_file,
    _read_file,
    _write_file,
)
from xsgent.errors import ToolError


def _make_context(root: Path) -> ToolContext:
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=root)
    return ToolContext(root=root, policy=policy)


def test_bom_detection_prefers_utf32_over_utf16_prefix() -> None:
    """UTF-32-LE (ff fe 00 00) 必须先于 UTF-16-LE (ff fe) 匹配。"""
    raw_32le = b"\xff\xfe\x00\x00" + "中".encode("utf-32-le")
    enc, bom = detect_bom(raw_32le)
    assert enc == "utf-32-le" and bom == b"\xff\xfe\x00\x00"
    text, spec = decode_text_bytes(raw_32le)
    assert text == "中" and spec.encoding == "utf-32-le" and spec.bom == b"\xff\xfe\x00\x00"
    assert encode_text_bytes(text, spec) == raw_32le

    raw_16le = b"\xff\xfe" + "中".encode("utf-16-le")
    text16, spec16 = decode_text_bytes(raw_16le)
    assert text16 == "中" and spec16.encoding == "utf-16-le" and spec16.bom == b"\xff\xfe"
    assert encode_text_bytes(text16, spec16) == raw_16le

    raw_utf8_bom = b"\xef\xbb\xbfhello\r\n"
    text8, spec8 = decode_text_bytes(raw_utf8_bom)
    assert text8 == "hello\r\n" and not text8.startswith("\ufeff")
    assert spec8.encoding == "utf-8" and spec8.bom == b"\xef\xbb\xbf" and spec8.newline == "\r\n"
    assert encode_text_bytes(text8, spec8) == raw_utf8_bom


def test_newline_profile_and_normalize_write_no_crcrlf() -> None:
    assert detect_newline_profile("a\nb\n") == "\n"
    assert detect_newline_profile("a\r\nb\r\n") == "\r\n"
    assert detect_newline_profile("a\rb\r") == "\r"
    assert detect_newline_profile("a\r\nb\nc") == "mixed"
    assert detect_newline_profile("plain") == "none"

    # 新建文件：即使传入 CRLF，也不二次转换为 CRCRLF
    out_new, spec_new = normalize_write_content("a\r\nb\r\n", existing_spec=None)
    assert out_new == "a\r\nb\r\n" and "\r\r\n" not in out_new and spec_new.encoding == "utf-8"

    # 覆盖既有 CRLF 文件：无论传入 LF 还是 CRLF，落盘均为单层 CRLF
    _, existing_crlf = decode_text_bytes(b"old\r\nline\r\n")
    out_lf, _ = normalize_write_content("x\ny\n", existing_spec=existing_crlf)
    out_crlf, _ = normalize_write_content("x\r\ny\r\n", existing_spec=existing_crlf)
    assert out_lf == "x\r\ny\r\n"
    assert out_crlf == "x\r\ny\r\n"


async def test_write_file_preserves_crlf_bom_and_rejects_binary(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path)

    # 1. 新建文件默认 LF；显式 CRLF 不产生 CRCRLF
    await _write_file(WriteFileArgs(path="new_lf.txt", content="a\nb\n"), ctx)
    assert (tmp_path / "new_lf.txt").read_bytes() == b"a\nb\n"

    await _write_file(WriteFileArgs(path="new_crlf.txt", content="a\r\nb\r\n"), ctx)
    assert (tmp_path / "new_crlf.txt").read_bytes() == b"a\r\nb\r\n"

    # 2. 覆盖既有 UTF-8 BOM + CRLF 文件：先读再写，保持 BOM 与 CRLF，且不重复 BOM
    bom_file = tmp_path / "bom_crlf.txt"
    bom_file.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")
    await _read_file(ReadFileArgs(path="bom_crlf.txt"), ctx)
    await _write_file(WriteFileArgs(path="bom_crlf.txt", content="one\nthree\n"), ctx)
    assert bom_file.read_bytes() == b"\xef\xbb\xbfone\r\nthree\r\n"

    # 3. 覆盖既有 UTF-16LE BOM 文件：保持 UTF-16LE 与 BOM
    u16_file = tmp_path / "u16.txt"
    u16_file.write_bytes(b"\xff\xfe" + "你好\r\n世界\r\n".encode("utf-16-le"))
    await _read_file(ReadFileArgs(path="u16.txt"), ctx)
    await _write_file(WriteFileArgs(path="u16.txt", content="你好\n朋友\n"), ctx)
    assert u16_file.read_bytes() == b"\xff\xfe" + "你好\r\n朋友\r\n".encode("utf-16-le")

    # 4. 不可解码的未知字节文件：read_file 与 write_file 均应拒绝且保留原文件字节
    raw_bad = b"\x80\x81\xffinvalid-bytes"
    bad_file = tmp_path / "bad.bin"
    bad_file.write_bytes(raw_bad)
    with pytest.raises(ToolError, match="无损解码"):
        await _read_file(ReadFileArgs(path="bad.bin"), ctx)
    with pytest.raises(ToolError, match="无损解码"):
        await _write_file(WriteFileArgs(path="bad.bin", content="overwrite"), ctx)
    assert bad_file.read_bytes() == raw_bad


async def test_edit_file_preserves_mixed_cr_no_trailing_newline_and_bom(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path)

    # 混合换行 + 无末尾换行 + UTF-8 BOM：未修改区域逐字节保真
    mixed = tmp_path / "mixed.txt"
    mixed.write_bytes(b"\xef\xbb\xbfline1\r\nline2\nline3")
    await _read_file(ReadFileArgs(path="mixed.txt"), ctx)
    await _edit_file(
        EditFileArgs(path="mixed.txt", old_string="line2", new_string="LINE_TWO"),
        ctx,
    )
    assert mixed.read_bytes() == b"\xef\xbb\xbfline1\r\nLINE_TWO\nline3"

    # 旧式 CR 文件：模型传入 LF 能匹配并保持 CR
    cr_file = tmp_path / "legacy_cr.txt"
    cr_file.write_bytes(b"a\rb\rc")
    await _read_file(ReadFileArgs(path="legacy_cr.txt"), ctx)
    await _edit_file(
        EditFileArgs(path="legacy_cr.txt", old_string="a\nb", new_string="a\nB"),
        ctx,
    )
    assert cr_file.read_bytes() == b"a\rB\rc"

    # multi_edit 在 UTF-16LE BOM + CRLF 上保真
    u16 = tmp_path / "multi_u16.txt"
    u16.write_bytes(b"\xff\xfe" + "甲\r\n乙\r\n丙".encode("utf-16-le"))
    await _read_file(ReadFileArgs(path="multi_u16.txt"), ctx)
    await _edit_file(
        MultiEditArgs(
            path="multi_u16.txt",
            edits=[
                FileEdit(old_string="甲", new_string="甲1"),
                FileEdit(old_string="丙", new_string="丙3"),
            ],
        ),
        ctx,
    )
    assert u16.read_bytes() == b"\xff\xfe" + "甲1\r\n乙\r\n丙3".encode("utf-16-le")


def test_stream_output_decoder_handles_split_utf8_and_windows_cp936() -> None:
    # POSIX / UTF-8：多字节 emoji + 中文跨 chunk 不乱码
    dec_utf8 = StreamOutputDecoder(is_windows=False)
    data = "你好🚀世界".encode()
    parts = [
        dec_utf8.decode(data[:2]),
        dec_utf8.decode(data[2:7]),
        dec_utf8.decode(data[7:], final=True),
    ]
    assert "".join(parts) == "你好🚀世界"
    assert dec_utf8.lossy is False

    # Windows OEM 回退：前缀 ASCII 后接跨 chunk CP936 中文，切换后不乱码
    dec_win = StreamOutputDecoder(is_windows=True, oem_encoding="cp936")
    cp936_raw = "ok: 拒绝访问\r\n".encode("cp936")
    out = (
        dec_win.decode(cp936_raw[:5])
        + dec_win.decode(cp936_raw[5:8])
        + dec_win.decode(cp936_raw[8:], final=True)
    )
    assert out == "ok: 拒绝访问\r\n"
    assert dec_win.encoding == "cp936"
    assert dec_win.lossy is False


async def test_background_pump_decodes_windows_cp936_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台任务采集流在 Windows 下遇到 CP936 中文输出应正确还原。"""
    monkeypatch.setattr("xsgent.winconsole.IS_WINDOWS", True)
    monkeypatch.setattr("xsgent.agent.text_codec.windows_oem_encoding", lambda: "cp936")

    stdout = asyncio.StreamReader()
    stderr = asyncio.StreamReader()
    cp936_msg = "服务启动成功\r\n".encode("cp936")
    # 故意拆分多字节汉字
    stdout.feed_data(cp936_msg[:3])
    stdout.feed_data(cp936_msg[3:])
    stdout.feed_eof()
    stderr.feed_eof()

    class FakeProc:
        pid = 12345
        returncode: int | None = 0

        def __init__(self) -> None:
            self.stdout = stdout
            self.stderr = stderr

        async def wait(self) -> int:
            return 0

    mgr = JobManager()
    log_path = tmp_path / "bg.log"
    job = Job(
        id="bg-cp936",
        command="fake",
        workspace_root=tmp_path,
        proc=FakeProc(),  # type: ignore[arg-type]
        log_path=log_path,
        started=0.0,
    )
    await mgr._pump(job)
    lines = [text for _no, text in job.lines]
    assert lines == ["服务启动成功"]
    assert "\ufffd" not in log_path.read_text(encoding="utf-8")


def test_bom_roundtrip_preserves_leading_content_feff() -> None:
    raw = b"\xef\xbb\xbf" + "\ufeff正文".encode()
    text, spec = decode_text_bytes(raw)
    assert text.startswith("\ufeff")
    assert encode_text_bytes(text, spec) == raw


async def test_write_mixed_noop_and_reject_ambiguous_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "mixed.txt"
    raw = b"one\r\ntwo\nthree"
    path.write_bytes(raw)
    ctx = _make_context(tmp_path)
    before = path.stat().st_mtime_ns
    await _write_file(WriteFileArgs(path=path.name, content="one\ntwo\nthree"), ctx)
    assert path.read_bytes() == raw and path.stat().st_mtime_ns == before
    with pytest.raises(ToolError, match="混合换行"):
        await _write_file(WriteFileArgs(path=path.name, content="one\nchanged\nthree"), ctx)
    assert path.read_bytes() == raw


async def test_write_rejects_oversize_unknown_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "large.txt"
    raw = b"\xff" * 32
    path.write_bytes(raw)
    monkeypatch.setattr("xsgent.agent.tools.MAX_READ_FILE_BYTES", 16)
    with pytest.raises(ToolError, match="文件过大"):
        await _write_file(WriteFileArgs(path=path.name, content="123"), _make_context(tmp_path))
    assert path.read_bytes() == raw


async def test_single_line_edit_inserting_newline_respects_crlf(tmp_path: Path) -> None:
    path = tmp_path / "win.txt"
    path.write_bytes(b"one\r\ntwo\r\n")
    await _edit_file(EditFileArgs(path=path.name, old_string="two", new_string="x\ny"),
                     _make_context(tmp_path))
    assert path.read_bytes() == b"one\r\nx\r\ny\r\n"


def test_stream_late_fallback_marks_prior_utf8_output_uncertain() -> None:
    decoder = StreamOutputDecoder(is_windows=True, oem_encoding="cp936")
    assert decoder.decode("你好".encode()) == "你好"
    decoder.decode("拒绝".encode("cp936"), final=True)
    assert decoder.uncertain
