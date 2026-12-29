"""会话日志压缩 codec：zstd（可选依赖）/ gzip（标准库回退）/ raw。"""

from __future__ import annotations

import gzip
import importlib
import io
from functools import lru_cache
from typing import Any

from xsgent.agent.storage.types import CodecUnavailableError, StorageError

VALID_COMPRESSION = ("auto", "zstd", "gzip", "off")
ZSTD_LEVEL = 3
GZIP_LEVEL = 6
ZSTD_INSTALL_HINT = (
    "读取 zstd 封存段需要 zstandard：请安装可选依赖"
    "（uv add 'xsgent[storage]' 或 pip install zstandard）"
)
SEGMENT_SUFFIXES = {".jsonl.zst": "zstd", ".jsonl.gz": "gzip", ".jsonl": "raw"}
CODEC_SUFFIXES = {"zstd": ".jsonl.zst", "gzip": ".jsonl.gz", "raw": ".jsonl"}


@lru_cache(maxsize=1)
def _zstd_modules() -> tuple[Any, ...]:
    """返回可用的 zstd 实现（第三方 zstandard 优先，其次 Python 3.14+ 标准库）。"""
    try:
        return (importlib.import_module("zstandard"),)
    except ImportError:
        pass
    try:
        return (importlib.import_module("compression.zstd"),)
    except ImportError:
        return ()


def codec_available(codec: str) -> bool:
    """当前解释器是否能读写指定 codec。"""
    if codec in ("raw", "gzip"):
        return True
    if codec == "zstd":
        return bool(_zstd_modules())
    return False


def select_codec(preference: str) -> str:
    """按配置偏好选出写入用 codec：auto 优先 zstd、缺库回退 gzip；显式缺库也回退不失败。"""
    pref = preference.strip().lower() if isinstance(preference, str) else "auto"
    if pref == "off":
        return "raw"
    if pref == "gzip":
        return "gzip"
    if pref == "zstd":
        return "zstd" if codec_available("zstd") else "gzip"
    if codec_available("zstd"):
        return "zstd"
    return "gzip"


def segment_suffix(codec: str) -> str:
    """封存段文件名后缀（标识其 codec）。"""
    return CODEC_SUFFIXES.get(codec, ".jsonl")


def suffix_codec(suffix: str) -> str | None:
    """从文件名后缀反推 codec；未知后缀返回 None。"""
    return SEGMENT_SUFFIXES.get(suffix)


def _is_python_zstandard(mod: Any) -> bool:
    """区分第三方 python-zstandard 与标准库 compression.zstd（同名类 API 不同）。"""
    return getattr(mod, "__name__", "") == "zstandard"


def _zstd_compress(data: bytes) -> bytes:
    modules = _zstd_modules()
    if not modules:
        raise CodecUnavailableError(ZSTD_INSTALL_HINT)
    mod = modules[0]
    if _is_python_zstandard(mod):
        return bytes(mod.ZstdCompressor(level=ZSTD_LEVEL).compress(data))
    return bytes(mod.compress(data, level=ZSTD_LEVEL))


def _zstd_decompress(data: bytes, expected_size: int | None) -> bytes:
    modules = _zstd_modules()
    if not modules:
        raise CodecUnavailableError(ZSTD_INSTALL_HINT)
    mod = modules[0]
    if _is_python_zstandard(mod):
        # python-zstandard：流式解压无需预知明文大小
        dctx = mod.ZstdDecompressor()
        with dctx.stream_reader(io.BytesIO(data)) as reader:
            return bytes(reader.read(expected_size + 1 if expected_size is not None else -1))
    if expected_size is not None:
        with mod.ZstdFile(io.BytesIO(data), "rb") as reader:
            return bytes(reader.read(expected_size + 1))
    return bytes(mod.decompress(data))


def _gzip_compress(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0)


def _gzip_decompress(data: bytes, expected_size: int | None) -> bytes:
    if expected_size is None:
        return gzip.decompress(data)
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as reader:
        return reader.read(expected_size + 1)


def compress_bytes(data: bytes, codec: str) -> bytes:
    """把明文块压缩为封存段内容。"""
    if codec == "raw":
        return data
    if codec == "gzip":
        return _gzip_compress(data)
    if codec == "zstd":
        return _zstd_compress(data)
    raise CodecUnavailableError(f"未知压缩 codec：{codec!r}")


def decompress_bytes(data: bytes, codec: str, *, expected_size: int | None = None) -> bytes:
    """解压封存段内容；缺 codec 依赖或数据损坏时抛 ``StorageError``。"""
    if codec == "raw":
        return data
    try:
        if codec == "gzip":
            return _gzip_decompress(data, expected_size)
        if codec == "zstd":
            return _zstd_decompress(data, expected_size)
    except CodecUnavailableError:
        raise
    except Exception as exc:  # gzip.BadGzipFile / zlib.error / ZstdError / EOFError 等
        raise StorageError(f"封存段解压失败（{codec}）：{exc}") from exc
    raise CodecUnavailableError(f"未知压缩 codec：{codec!r}")


def _apply_all(data: bytes, codec: str) -> bytes:
    """测试/诊断辅助：压缩再解压回环。"""
    return decompress_bytes(compress_bytes(data, codec), codec, expected_size=len(data))
