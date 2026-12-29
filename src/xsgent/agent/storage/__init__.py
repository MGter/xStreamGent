"""会话日志存储适配层：把会话的"逻辑明文 JSONL 流"与磁盘物理布局解耦。

上层（``SessionStore``、审计、用量扫描、Web 指纹）只通过这里的协议访问会话日志，
不直接读写 ``<id>.jsonl``。当前实现是活跃明文段 + 封存压缩段（``LocalSessionLog``），
物理编码与清单映射对上层透明。
"""

from __future__ import annotations

from xsgent.agent.storage.codec import (
    VALID_COMPRESSION,
    CodecUnavailableError,
    codec_available,
    compress_bytes,
    decompress_bytes,
    segment_suffix,
    select_codec,
)
from xsgent.agent.storage.config import (
    DEFAULT_SEAL_BYTES,
    DEFAULT_SEAL_HARD_BYTES,
    StorageSettings,
    load_storage_settings,
)
from xsgent.agent.storage.log import SESSION_ID_PATTERN, LocalSessionLog, SessionLog
from xsgent.agent.storage.manifest import SegmentPlainCache, segment_cache
from xsgent.agent.storage.types import (
    TAIL_SIG_BYTES,
    AppendResult,
    FileFingerprint,
    IncrementalRead,
    SealResult,
    StorageError,
    StoredSummary,
)
from xsgent.agent.storage.writer_lease import (
    DeliveryConsistencyError,
    DeliveryIntent,
    DeliverySnapshot,
    SettlementLedger,
    SettlementReconcileError,
    WorktreeBusyError,
    WriterFenceError,
    WriterLeaseError,
    WriterLeaseManager,
    WriterLeaseRecord,
    is_heartbeat_stale,
    reconcile_delivery_intent,
    verify_delivery_consistency,
)

__all__ = [
    "DEFAULT_SEAL_BYTES",
    "DEFAULT_SEAL_HARD_BYTES",
    "SESSION_ID_PATTERN",
    "TAIL_SIG_BYTES",
    "VALID_COMPRESSION",
    "AppendResult",
    "CodecUnavailableError",
    "DeliveryConsistencyError",
    "DeliveryIntent",
    "DeliverySnapshot",
    "FileFingerprint",
    "IncrementalRead",
    "LocalSessionLog",
    "SealResult",
    "SegmentPlainCache",
    "SessionLog",
    "SettlementLedger",
    "SettlementReconcileError",
    "StorageError",
    "StorageSettings",
    "StoredSummary",
    "WorktreeBusyError",
    "WriterFenceError",
    "WriterLeaseError",
    "WriterLeaseManager",
    "WriterLeaseRecord",
    "codec_available",
    "compress_bytes",
    "decompress_bytes",
    "is_heartbeat_stale",
    "load_storage_settings",
    "reconcile_delivery_intent",
    "segment_cache",
    "segment_suffix",
    "select_codec",
    "verify_delivery_consistency",
]
