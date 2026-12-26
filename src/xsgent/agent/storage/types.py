"""存储适配层共享类型：日志指纹、追加结果与增量读结果。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 增量续播校验用的尾部签名字节数
TAIL_SIG_BYTES = 64


class StorageError(Exception):
    """会话日志存储层错误。"""


class CodecUnavailableError(StorageError):
    """读取压缩段所需的 codec 不可用（缺少可选依赖）。"""


@dataclass(frozen=True, slots=True)
class FileFingerprint:
    """活跃明文段的磁盘指纹，叠加封存清单指纹后用于所有缓存新鲜度校验。"""

    mtime_ns: int
    size: int
    ino: int
    mtime: float
    manifest_mtime_ns: int = 0
    manifest_size: int = 0
    manifest_ino: int = 0

    def matches(self, other: FileFingerprint) -> bool:
        """两个指纹是否完全一致（活跃段 + 封存清单）。"""
        return (
            self.mtime_ns == other.mtime_ns
            and self.size == other.size
            and self.ino == other.ino
            and self.manifest_mtime_ns == other.manifest_mtime_ns
            and self.manifest_size == other.manifest_size
            and self.manifest_ino == other.manifest_ino
        )

    def text_key(self) -> tuple[int, int, int, int, int, int]:
        """用于 JSON 扫描缓存条目的扁平比较键。"""
        return (
            self.mtime_ns,
            self.size,
            self.ino,
            self.manifest_mtime_ns,
            self.manifest_size,
            self.manifest_ino,
        )


@dataclass(frozen=True, slots=True)
class AppendResult:
    """一次事件追加的结果：写入后的活跃段指纹与本行明文编码字节数。"""

    fingerprint: FileFingerprint | None
    line_bytes: int


@dataclass(frozen=True, slots=True)
class IncrementalRead:
    """从已知逻辑偏移续读的结果：新增完整行字节、新偏移与新尾部签名。"""

    data: bytes
    offset: int
    tail_sig: bytes


@dataclass(frozen=True, slots=True)
class StoredSummary:
    """清单里的摘要快照：只保证覆盖逻辑流前 ``covered_bytes`` 字节。"""

    key: str
    version: int
    covered_bytes: int
    data: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SealResult:
    """一次封存尝试的结果。

    status：sealed（写入了新封存段）/ trimmed（只回收了待截前缀）/ skipped（未达阈值）/
    busy（拿不到独占锁）/ empty（没有可封存内容）/ disabled（compression = off）。
    """

    status: str
    sealed_bytes: int = 0
    active_bytes: int = 0
    segment: str | None = None
