"""跨平台文本编码、换行保真与流式输出解码（XP-03 / XP-04，仅标准库）。

区分三类文本：
1. 应用自有协议与持久化数据：调用方固定 UTF-8 无 BOM + LF；
2. 用户工作区文本文件：BOM 优先（UTF-32 先于 UTF-16，防前缀冲突），无 BOM 严格 UTF-8，
   不可解码时拒绝修改，写回时保留原编码、BOM 与换行风格；
3. 子进程命令/日志输出：支持跨 chunk 增量解码，Windows 下 UTF-8 失败时按 OEM 代码页回退。
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass

# 顺序敏感：4 字节 UTF-32-LE BOM (\xff\xfe\x00\x00) 必须在 2 字节 UTF-16-LE (\xff\xfe) 之前。
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


@dataclass(frozen=True)
class TextFileSpec:
    """用户文本文件的编码与换行元数据快照。"""

    encoding: str = "utf-8"
    bom: bytes = b""
    newline: str = "\n"  # "\n" | "\r\n" | "\r" | "mixed" | "none"
    lossless: bool = True


def detect_bom(raw: bytes) -> tuple[str | None, bytes]:
    """检测字节流开头的 BOM；返回 ``(encoding, bom_bytes)``，无 BOM 返回 ``(None, b'')``。"""
    for prefix, encoding in _BOMS:
        if raw.startswith(prefix):
            return encoding, prefix
    return None, b""


def detect_newline_profile(text: str) -> str:
    """识别文本的换行风格：``'\\n'``、``'\\r\\n'``、``'\\r'``、``'mixed'`` 或 ``'none'``。"""
    crlf = text.count("\r\n")
    lf_only = text.count("\n") - crlf
    cr_only = text.count("\r") - crlf
    kinds = [
        nl
        for nl, count in (("\r\n", crlf), ("\n", lf_only), ("\r", cr_only))
        if count > 0
    ]
    if not kinds:
        return "none"
    if len(kinds) == 1:
        return kinds[0]
    return "mixed"


def decode_text_bytes(
    raw: bytes,
    *,
    explicit_encoding: str | None = None,
) -> tuple[str, TextFileSpec]:
    """严格解码用户文本字节流，剥离 BOM 而不将其混入正文。"""
    bom_encoding, bom = detect_bom(raw)
    if bom_encoding is not None:
        encoding = bom_encoding
        payload = raw[len(bom) :]
    elif explicit_encoding is not None:
        encoding = explicit_encoding
        payload = raw
    else:
        encoding = "utf-8"
        payload = raw
    text = payload.decode(encoding, errors="strict")
    spec = TextFileSpec(
        encoding=encoding,
        bom=bom,
        newline=detect_newline_profile(text),
        lossless=True,
    )
    return text, spec


def encode_text_bytes(text: str, spec: TextFileSpec) -> bytes:
    """按给定 ``TextFileSpec`` 严格编码回字节流并还原原始 BOM（不重复写入 BOM）。"""
    # decode_text_bytes 已剥离传输 BOM；正文中的 U+FEFF 是数据，不能再删。
    return spec.bom + text.encode(spec.encoding, errors="strict")


def normalize_write_content(
    content: str,
    *,
    existing_spec: TextFileSpec | None,
) -> tuple[str, TextFileSpec]:
    """按 XP-04 契约计算 ``write_file`` 应落盘的文本与编码规格，彻底避免 CRCRLF。"""
    if existing_spec is None:
        # 新建文件：默认 UTF-8 无 BOM；保持传入换行（默认 LF），不二次替换 \n -> os.linesep
        spec = TextFileSpec(
            encoding="utf-8",
            bom=b"",
            newline=detect_newline_profile(content),
            lossless=True,
        )
        return content, spec

    target_nl = existing_spec.newline
    if target_nl in ("\r\n", "\n", "\r"):
        # 先统一归约到 \n，再映射到既有单一种类换行，输入已是 CRLF 时不会变成 CRCRLF
        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        final_text = normalized if target_nl == "\n" else normalized.replace("\n", target_nl)
    else:
        # 既有文件为 mixed 或无换行：保持调用方传入内容原样，不做无依据全局转换
        final_text = content
    return final_text, existing_spec


class StreamOutputDecoder:
    """子进程流式增量解码器：跨 chunk 保真，Windows UTF-8 失败时切到 OEM 代码页。"""

    def __init__(self, *, is_windows: bool = False, oem_encoding: str | None = None) -> None:
        self._is_windows = is_windows
        self._oem_encoding = oem_encoding
        self._encoding = "utf-8"
        self._lossy = False
        self._decoder: codecs.IncrementalDecoder = codecs.getincrementaldecoder("utf-8")(
            "strict" if is_windows else "replace"
        )
        self._fallback_active = False
        self._emitted_non_ascii = False
        self._uncertain = False

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def lossy(self) -> bool:
        return self._lossy

    @property
    def uncertain(self) -> bool:
        return self._uncertain

    def decode(self, chunk: bytes, *, final: bool = False) -> str:
        if not self._is_windows or self._fallback_active:
            out = self._decoder.decode(chunk, final=final)
            if "\ufffd" in out:
                self._lossy = True
            return out
        try:
            out = self._decoder.decode(chunk, final=final)
            self._emitted_non_ascii |= not out.isascii() and bool(out)
            return out
        except UnicodeDecodeError:
            # 取出 strict UTF-8 解码器中尚未消费的残余字节，与当前 chunk 合并后切至 OEM 增量解码
            pending, _ = self._decoder.getstate()
            combined = bytes(pending) + chunk
            fallback = self._oem_encoding or "utf-8"
            self._encoding = fallback
            self._fallback_active = True
            # 已展示的非 ASCII UTF-8 文本不能追溯重新解码。
            self._uncertain = self._emitted_non_ascii
            try:
                self._decoder = codecs.getincrementaldecoder(fallback)("replace")
            except LookupError:
                self._encoding = "utf-8"
                self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
            out = self._decoder.decode(combined, final=final)
            if "\ufffd" in out:
                self._lossy = True
            return out


def windows_oem_encoding() -> str:
    """Windows 控制台程序（cmd 等）输出使用的 OEM 代码页，例如中文系统为 cp936。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    kernel32.GetOEMCP.argtypes = ()
    kernel32.GetOEMCP.restype = wintypes.UINT
    return f"cp{kernel32.GetOEMCP()}"
