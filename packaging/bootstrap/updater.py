#!/usr/bin/env python3
"""xsgent 独立事务更新器（0046 U2a/U2b/U3）。

硬边界：
- 零 xsgent Core 导入（仅依赖标准库 + 可选 cryptography 用于 Ed25519 离线验签）。
- 永不触碰 $XSGENT_HOME（~/.xsgent/sessions、settings.toml、memory 等用户数据）。
- 仅操作受管根目录 $XDG_DATA_HOME/xsgent/{bootstrap,versions,current,previous,update}。
- 通过固定无参 systemd unit (`xsgent-updater.service` -> `updater.py execute-pending`)
  或本地 CLI 驱动，所有持久化文件通过 fsync + os.replace 原子写入。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

UPDATER_PROTOCOL_VERSION = 1
MAX_BUNDLE_BYTES = 256 * 1024 * 1024  # 256 MiB
MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_TAR_MEMBERS = 10_000
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
ALLOWED_BUNDLE_RELATIVE_PREFIXES = (
    "install.sh",
    "constraints.txt",
    "requirements-",
    "bootstrap/",
    "xsgent-",
)
TERMINAL_STATES = frozenset({"idle", "available", "committed", "rolled_back", "recovery_required"})
VALID_STATES = frozenset(
    {
        "idle",
        "checking",
        "available",
        "downloading",
        "verifying",
        "preparing",
        "staged",
        "waiting_idle",
        "draining",
        "switching",
        "starting",
        "health_check",
        "committed",
        "rollback",
        "rolled_back",
        "recovery_required",
    }
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")


class UpdaterError(RuntimeError):
    """更新器可诊断错误，附带稳定退出码与错误码。"""

    def __init__(self, message: str, *, code: str = "update_error", exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def managed_root_dir(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    env_root = os.environ.get("XSGENT_MANAGED_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
    return (base / "xsgent").resolve()


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    """原子写入 JSON（mkstemp + write + flush + fsync + chmod + os.replace）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def append_history(root: Path, event: dict[str, Any]) -> None:
    history = root / "update" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": _utc_now_iso(), **event}
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with history.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_file(path: Path, *, checkpoint=lambda: None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            checkpoint()
            digest.update(chunk)
    return digest.hexdigest()


@contextlib.contextmanager
def exclusive_updater_lock(root: Path) -> Any:
    """获取更新器互斥文件锁（非阻塞），防止并发更新事务冲突。"""
    lock_path = root / "update" / "lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(fd, False)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdaterError(
                "已有更新事务正在执行，请稍后再试",
                code="busy",
                exit_code=20,
            ) from exc
        yield fd
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def probe_writer_idle(root: Path) -> bool:
    """尝试以非阻塞排他锁探测 update/writer.lock；成功说明无活跃长驻写者。"""
    lock_path = root / "update" / "writer.lock"
    if not lock_path.exists():
        return True
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(fd, False)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def wait_for_writers_idle(root: Path, *, timeout_seconds: float = 30.0, poll: float = 0.2) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        if probe_writer_idle(root):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def validate_download_url(url: str, *, allow_file_scheme: bool = False) -> urllib.parse.ParseResult:
    """严格校验下载 URL：仅允许 HTTPS 与 GitHub 白名单域名，拒绝私网/回环 IP（SSRF 防护）。"""
    parsed = urllib.parse.urlparse(url.strip())
    if allow_file_scheme and parsed.scheme == "file":
        return parsed
    if parsed.scheme != "https":
        raise UpdaterError(f"下载 URL 必须使用 https：{url}", code="invalid_url", exit_code=21)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise UpdaterError("下载 URL 不允许凭据或自定义端口", code="invalid_url")
    if not host:
        raise UpdaterError("下载 URL 缺少主机名", code="invalid_url", exit_code=21)
    # 拒绝直接 IP 字面量与内网地址
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        raise UpdaterError(f"禁止使用 IP 字面量下载：{host}", code="ssrf_blocked", exit_code=21)
    if host not in ALLOWED_DOWNLOAD_HOSTS:
        raise UpdaterError(
            f"下载域名不在白名单内：{host}",
            code="untrusted_host",
            exit_code=21,
        )
    # 使用宿主显式配置的 HTTPS 代理时，目标 DNS 由代理解析；仍严格固定
    # GitHub HTTPS 域名和端口，TLS、Ed25519 与资产哈希照常校验。
    if urllib.request.getproxies().get("https") and not urllib.request.proxy_bypass(host):
        return parsed
    # 直连时校验全部解析结果均为公网地址
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UpdaterError("发布主机 DNS 解析失败", code="network_error") from exc
    for _, _, _, _, sockaddr in infos:
        addr = str(sockaddr[0])
        with contextlib.suppress(ValueError):
            resolved = ipaddress.ip_address(addr)
            if (
                not resolved.is_global
                or resolved.is_private
                or resolved.is_loopback
                or resolved.is_link_local
                or resolved.is_multicast
                or resolved.is_reserved
            ):
                raise UpdaterError(
                    f"下载域名解析到了非公网地址：{host} -> {addr}",
                    code="ssrf_blocked",
                    exit_code=21,
                )
    return parsed


def verify_manifest_offline(
    manifest: dict[str, Any],
    signature_doc: dict[str, Any],
    trusted_keys: dict[str, Any],
    *,
    expected_repository: str | None = None,
    expected_channel: str | None = None,
    min_release_sequence: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """零 Core 依赖离线 Ed25519 验签 + 防回退/协议兼容校验。"""
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise UpdaterError("manifest schema_version 不受支持", code="verify_failed", exit_code=21)
    for key in ("key_id", "repository", "version", "tag", "commit", "channel", "published_at"):
        val = manifest.get(key)
        if not isinstance(val, str) or not val.strip():
            raise UpdaterError(f"manifest 缺少字段 {key}", code="verify_failed", exit_code=21)
    if not _TAG_RE.fullmatch(manifest["tag"]) or not _HEX40_RE.fullmatch(manifest["commit"]):
        raise UpdaterError("manifest tag 或 commit 格式不合法", code="verify_failed", exit_code=21)
    seq = manifest.get("release_sequence")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise UpdaterError("manifest release_sequence 不合法", code="verify_failed", exit_code=21)
    min_proto = manifest.get("minimum_updater_protocol", 1)
    if isinstance(min_proto, bool) or not isinstance(min_proto, int) or min_proto <= 0:
        raise UpdaterError(
            "manifest minimum_updater_protocol 不合法", code="verify_failed", exit_code=21
        )
    if min_proto > UPDATER_PROTOCOL_VERSION:
        raise UpdaterError(
            f"当前更新器协议版本 {UPDATER_PROTOCOL_VERSION} 低于要求 {min_proto}",
            code="protocol_too_old",
            exit_code=21,
        )
    if not isinstance(signature_doc, dict) or signature_doc.get("algorithm") != "ed25519":
        raise UpdaterError("签名文件格式或算法不受支持", code="verify_failed", exit_code=21)
    if signature_doc.get("key_id") != manifest["key_id"]:
        raise UpdaterError("签名 key_id 与 manifest 不匹配", code="verify_failed", exit_code=21)

    keys = trusted_keys.get("keys") if isinstance(trusted_keys, dict) else None
    if not isinstance(keys, list):
        raise UpdaterError("trusted_keys.json 损坏", code="verify_failed", exit_code=21)
    matched: dict[str, Any] | None = None
    for entry in keys:
        if isinstance(entry, dict) and entry.get("key_id") == manifest["key_id"]:
            matched = entry
            break
    if matched is None:
        raise UpdaterError(
            f"未受信任的签名公钥：{manifest['key_id']}", code="verify_failed", exit_code=21
        )
    if matched.get("status") != "active":
        raise UpdaterError(
            f"签名公钥非激活状态：{manifest['key_id']} ({matched.get('status')})",
            code="verify_failed",
            exit_code=21,
        )
    not_after = matched.get("not_after")
    if isinstance(not_after, str) and not_after.strip():
        check_now = now or datetime.now(UTC)
        expiry = datetime.fromisoformat(not_after.replace("Z", "+00:00"))
        if check_now > expiry:
            raise UpdaterError(
                f"签名公钥已过期：{manifest['key_id']}", code="verify_failed", exit_code=21
            )

    payload = canonical_json_bytes(manifest)
    digest = hashlib.sha256(payload).hexdigest()
    if signature_doc.get("manifest_sha256") != digest:
        raise UpdaterError("manifest 摘要校验失败", code="verify_failed", exit_code=21)

    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519

        pub_raw = base64.b64decode(str(matched.get("public_key_b64", "")).strip(), validate=True)
        sig_raw = base64.b64decode(
            str(signature_doc.get("signature_b64", "")).strip(), validate=True
        )
        pub = ed25519.Ed25519PublicKey.from_public_bytes(pub_raw)
        pub.verify(sig_raw, payload)
    except Exception as exc:
        raise UpdaterError("Ed25519 离线签名校验失败", code="verify_failed", exit_code=21) from exc

    if expected_repository and manifest["repository"] != expected_repository:
        raise UpdaterError("manifest 仓库标识不匹配", code="verify_failed", exit_code=21)
    if expected_channel and manifest["channel"] != expected_channel:
        raise UpdaterError("manifest 发布渠道不匹配", code="verify_failed", exit_code=21)
    if min_release_sequence is not None and seq < min_release_sequence:
        raise UpdaterError(
            f"拒绝降级/重放：release_sequence={seq} < {min_release_sequence}",
            code="downgrade_blocked",
            exit_code=21,
        )
    return matched


def safe_extract_bundle(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_members: int = MAX_TAR_MEMBERS,
    max_total_bytes: int = MAX_EXTRACT_BYTES,
    checkpoint=lambda: None,
) -> Path:
    """安全解压 release tarball：拦截路径穿越、软硬链接、设备节点、setuid、大小写冲突与超限。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    total_bytes = 0
    seen_lower: set[str] = set()
    top_dirs: set[str] = set()

    with tarfile.open(archive_path, "r:gz") as tf:
        for idx, member in enumerate(tf, 1):
            checkpoint()
            if idx > max_members:
                raise UpdaterError("归档成员数超过上限", code="unsafe_archive", exit_code=21)
            raw_name = member.name
            if not raw_name or raw_name.startswith("/") or raw_name.startswith("\\"):
                raise UpdaterError(
                    f"归档含绝对路径：{raw_name}", code="unsafe_archive", exit_code=21
                )
            norm = posixpath.normpath(raw_name)
            parts = norm.split("/")
            if any(part in ("..", "") for part in raw_name.split("/")):
                raise UpdaterError(
                    f"归档含路径穿越：{raw_name}", code="unsafe_archive", exit_code=21
                )
            lower_key = norm.lower()
            if lower_key in seen_lower:
                raise UpdaterError(
                    f"归档含大小写冲突路径：{raw_name}", code="unsafe_archive", exit_code=21
                )
            seen_lower.add(lower_key)

            if member.issym() or member.islnk():
                raise UpdaterError(
                    f"归档禁止软链/硬链成员：{raw_name}", code="unsafe_archive", exit_code=21
                )
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise UpdaterError(
                    f"归档禁止特殊设备节点：{raw_name}", code="unsafe_archive", exit_code=21
                )
            if member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise UpdaterError(
                    f"归档禁止 setuid/setgid/sticky 位：{raw_name}",
                    code="unsafe_archive",
                    exit_code=21,
                )
            if not (member.isdir() or member.isfile()):
                raise UpdaterError(
                    f"归档含不支持的成员类型：{raw_name}", code="unsafe_archive", exit_code=21
                )

            top_dirs.add(parts[0])
            if len(parts) > 1:
                rel_inside = "/".join(parts[1:])
                if not any(
                    rel_inside == prefix.rstrip("/") or rel_inside.startswith(prefix)
                    for prefix in ALLOWED_BUNDLE_RELATIVE_PREFIXES
                ):
                    raise UpdaterError(
                        f"归档含非白名单文件：{rel_inside}", code="unsafe_archive", exit_code=21
                    )

            target = (resolved_dest / norm).resolve()
            if resolved_dest not in target.parents and target != resolved_dest:
                raise UpdaterError(f"解压目标越界：{raw_name}", code="unsafe_archive", exit_code=21)

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            if member.size < 0 or total_bytes + member.size > max_total_bytes:
                raise UpdaterError("归档解压总大小超过上限", code="unsafe_archive", exit_code=21)
            total_bytes += member.size
            target.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise UpdaterError(
                    f"无法读取归档成员：{raw_name}", code="unsafe_archive", exit_code=21
                )
            with src_fh, target.open("wb") as out_fh:
                while chunk := src_fh.read(1024 * 1024):
                    checkpoint()
                    out_fh.write(chunk)
            safe_mode = 0o755 if (member.mode & 0o111) else 0o644
            os.chmod(target, safe_mode)

    if len(top_dirs) != 1:
        raise UpdaterError(
            f"归档必须包含唯一顶层目录，实际：{sorted(top_dirs)}",
            code="unsafe_archive",
            exit_code=21,
        )
    return resolved_dest / next(iter(top_dirs))


def atomic_symlink_replace(link_path: Path, target_rel: str) -> None:
    """使用临时软链 + os.replace 原子替换符号链接。"""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        os.symlink(target_rel, tmp_link)
        os.replace(tmp_link, link_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_link.unlink(missing_ok=True)
        raise


def default_transaction_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "state": "idle",
        "state_revision": 0,
        "operation_id": "",
        "started_at": "",
        "updated_at": _utc_now_iso(),
        "from_version": "",
        "target_version": "",
        "target_tag": "",
        "target_commit": "",
        "target_sequence": 0,
        "staged_version_dir": "",
        "pending_action": "",
        "candidate": None,
        "last_error": None,
    }


def load_transaction(root: Path) -> dict[str, Any]:
    tx = read_json_file(root / "update" / "transaction.json")
    if tx is None or tx.get("state") not in VALID_STATES:
        return default_transaction_state()
    return tx


def save_transaction(
    root: Path,
    tx: dict[str, Any],
    *,
    new_state: str | None = None,
    bump_revision: bool = True,
) -> dict[str, Any]:
    updated = dict(tx)
    if new_state is not None:
        if new_state not in VALID_STATES:
            raise UpdaterError(f"非法事务状态：{new_state}")
        updated["state"] = new_state
    if bump_revision:
        updated["state_revision"] = int(updated.get("state_revision", 0)) + 1
    updated["updated_at"] = _utc_now_iso()
    atomic_write_json(root / "update" / "transaction.json", updated)
    return updated


def write_maintenance(root: Path, *, operation_id: str, reason: str = "updating") -> None:
    atomic_write_json(
        root / "update" / "maintenance.json",
        {
            "schema_version": 1,
            "active": True,
            "operation_id": operation_id,
            "reason": reason,
            "updated_at": _utc_now_iso(),
        },
        mode=0o644,
    )


def clear_maintenance(root: Path) -> None:
    with contextlib.suppress(OSError):
        (root / "update" / "maintenance.json").unlink(missing_ok=True)


def current_receipt(root: Path) -> dict[str, Any] | None:
    current = root / "current"
    if not current.exists():
        return None
    return read_json_file(current / "install-receipt.json")


def probe_http_health(
    url: str,
    *,
    expected_version: str | None = None,
    probes: int = 3,
    interval_seconds: float = 0.5,
    timeout_seconds: float = 3.0,
) -> bool:
    """对 Web `/api/update/health` 连续探活 N 次，确认新版本存活且版本一致。"""
    for idx in range(probes):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, dict) or not data.get("ok"):
                    return False
                if expected_version and data.get("version") != expected_version:
                    return False
        except Exception:
            return False
        if idx + 1 < probes:
            time.sleep(interval_seconds)
    return True


def switch_current_to_staged(root: Path, staged_dir_name: str) -> tuple[str, str]:
    """原子切换 current -> versions/<staged_dir_name>，并把原 current 记录到 previous。"""
    target_dir = root / "versions" / staged_dir_name
    if not target_dir.is_dir():
        raise UpdaterError(
            f"预备版本目录不存在：{staged_dir_name}", code="missing_staged", exit_code=22
        )
    current_link = root / "current"
    prev_rel = ""
    if current_link.is_symlink():
        prev_rel = os.readlink(current_link)
        if prev_rel and prev_rel != f"versions/{staged_dir_name}":
            atomic_symlink_replace(root / "previous", prev_rel)
    new_rel = f"versions/{staged_dir_name}"
    atomic_symlink_replace(current_link, new_rel)
    return prev_rel, new_rel


def rollback_to_previous(root: Path, *, operation_id: str = "") -> dict[str, Any]:
    """把 current 原子回切到 previous，并清理维护标记。"""
    prev_link = root / "previous"
    if not prev_link.is_symlink():
        raise UpdaterError(
            "没有可回滚的上一版本（previous 不存在）", code="no_previous", exit_code=24
        )
    prev_rel = os.readlink(prev_link)
    prev_target = (root / prev_rel).resolve()
    if not prev_target.is_dir():
        raise UpdaterError(
            f"previous 指向的目录已损坏或不存在：{prev_rel}", code="broken_previous", exit_code=24
        )
    current_link = root / "current"
    old_current = os.readlink(current_link) if current_link.is_symlink() else ""
    atomic_symlink_replace(current_link, prev_rel)
    clear_maintenance(root)
    tx = load_transaction(root)
    tx["operation_id"] = operation_id or tx.get("operation_id") or f"rollback-{int(time.time())}"
    tx["pending_action"] = ""
    tx["last_error"] = None
    tx = save_transaction(root, tx, new_state="rolled_back")
    append_history(
        root,
        {
            "action": "rollback",
            "operation_id": tx["operation_id"],
            "from": old_current,
            "to": prev_rel,
            "result": "rolled_back",
        },
    )
    return tx


def recover_unfinished_transaction(root: Path) -> dict[str, Any]:
    """崩溃恢复：按事务状态自动回滚、清理维护标记或标记 recovery_required。"""
    tx = load_transaction(root)
    state = tx.get("state", "idle")
    if state in TERMINAL_STATES:
        return tx
    if state in ("downloading", "verifying", "preparing", "staged", "waiting_idle", "draining"):
        clear_maintenance(root)
        tx["pending_action"] = ""
        tx["last_error"] = {
            "code": "interrupted",
            "message": f"更新在 {state} 阶段中断，已恢复空闲",
        }
        tx = save_transaction(root, tx, new_state="idle")
        append_history(root, {"action": "recover", "from_state": state, "result": "idle"})
        return tx
    if state in ("switching", "starting", "health_check", "rollback"):
        try:
            return rollback_to_previous(root, operation_id=tx.get("operation_id", ""))
        except UpdaterError as exc:
            clear_maintenance(root)
            tx["pending_action"] = ""
            tx["last_error"] = {"code": "recovery_required", "message": str(exc)}
            tx = save_transaction(root, tx, new_state="recovery_required")
            append_history(
                root,
                {"action": "recover", "from_state": state, "result": "recovery_required"},
            )
            return tx
    return tx


def prune_old_versions(root: Path, *, keep_extra: int = 1) -> list[str]:
    """安全清理旧版本目录：永不删除 current、previous 或 transaction.staged_version_dir。"""
    versions_dir = root / "versions"
    if not versions_dir.is_dir():
        return []
    protected: set[Path] = set()
    for link_name in ("current", "previous"):
        link = root / link_name
        if link.is_symlink() or link.exists():
            with contextlib.suppress(OSError):
                protected.add(link.resolve())
    tx = load_transaction(root)
    staged_name = str(tx.get("staged_version_dir") or "").strip()
    if staged_name:
        protected.add((versions_dir / staged_name).resolve())

    candidates: list[Path] = []
    for child in versions_dir.iterdir():
        if not child.is_dir():
            continue
        if child.resolve() in protected:
            continue
        candidates.append(child)
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for stale in candidates[max(0, keep_extra) :]:
        shutil.rmtree(stale, ignore_errors=True)
        removed.append(stale.name)
    return removed


def execute_pending_transaction(
    root: Path,
    *,
    health_url: str | None = None,
    restart_cmd: list[str] | None = None,
    writer_wait_timeout: float = 30.0,
) -> dict[str, Any]:
    """执行 transaction.json 中待处理的切换/回滚事务（固定无参 systemd unit 的唯一入口）。"""
    with exclusive_updater_lock(root):
        tx = load_transaction(root)
        action = str(tx.get("pending_action") or "").strip()
        op_id = str(tx.get("operation_id") or "").strip()
        if not action:
            return tx

        if action == "rollback":
            tx = rollback_to_previous(root, operation_id=op_id)
            if restart_cmd:
                subprocess.run(restart_cmd, check=False)
            return tx

        if action != "install":
            raise UpdaterError(
                f"不支持的 pending_action：{action}", code="invalid_action", exit_code=1
            )

        staged_name = str(tx.get("staged_version_dir") or "").strip()
        if not staged_name:
            raise UpdaterError(
                "缺少 staged_version_dir，无法执行切换", code="missing_staged", exit_code=22
            )

        tx = save_transaction(root, tx, new_state="waiting_idle")
        write_maintenance(root, operation_id=op_id, reason="draining_for_update")
        if not wait_for_writers_idle(root, timeout_seconds=writer_wait_timeout):
            clear_maintenance(root)
            tx["pending_action"] = ""
            tx["last_error"] = {"code": "writer_busy", "message": "等待活跃会话/任务排空超时"}
            tx = save_transaction(root, tx, new_state="staged")
            raise UpdaterError("等待活跃写者释放超时", code="writer_busy", exit_code=20)

        tx = save_transaction(root, tx, new_state="draining")
        tx = save_transaction(root, tx, new_state="switching")
        switch_current_to_staged(root, staged_name)

        tx = save_transaction(root, tx, new_state="starting")
        if restart_cmd:
            proc = subprocess.run(restart_cmd, check=False)
            if proc.returncode != 0:
                tx = rollback_to_previous(root, operation_id=op_id)
                subprocess.run(restart_cmd, check=False)
                raise UpdaterError(
                    f"新版本服务启动失败（exit={proc.returncode}），已自动回滚",
                    code="start_failed_rolled_back",
                    exit_code=23,
                )

        tx = save_transaction(root, tx, new_state="health_check")
        effective_health_url = health_url or os.environ.get("XSGENT_UPDATE_HEALTH_URL", "").strip()
        if effective_health_url:
            expected_ver = str(tx.get("target_version") or "").strip() or None
            healthy = probe_http_health(effective_health_url, expected_version=expected_ver)
            if not healthy:
                tx = rollback_to_previous(root, operation_id=op_id)
                if restart_cmd:
                    subprocess.run(restart_cmd, check=False)
                raise UpdaterError(
                    "新版本健康探活失败，已自动回滚至上一版本",
                    code="health_failed_rolled_back",
                    exit_code=23,
                )

        # 健康探活通过：先写 committed 再删 maintenance.json（Web 只读模式原地转正，无需二次重启）
        tx["pending_action"] = ""
        tx["last_error"] = None
        tx = save_transaction(root, tx, new_state="committed")
        clear_maintenance(root)
        append_history(
            root,
            {
                "action": "install",
                "operation_id": op_id,
                "from_version": tx.get("from_version", ""),
                "to_version": tx.get("target_version", ""),
                "staged_version_dir": staged_name,
                "result": "committed",
            },
        )
        prune_old_versions(root, keep_extra=1)
        return tx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xsgent 独立事务更新器（0046）")
    parser.add_argument("--root", type=Path, default=None, help="受管根目录覆盖路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="输出当前事务与版本状态 JSON")
    sub.add_parser("recover", help="执行崩溃恢复")
    sub.add_parser("rollback", help="立即回滚到 previous 版本")
    sub.add_parser("prune", help="清理过期旧版本目录")

    p_exec = sub.add_parser("execute-pending", help="执行 transaction.json 中待处理的切换/回滚")
    p_exec.add_argument("--health-url", default=None)
    p_exec.add_argument("--writer-timeout", type=float, default=30.0)
    p_exec.add_argument("--no-restart", action="store_true")

    args = parser.parse_args(argv)
    root = managed_root_dir(args.root)

    try:
        if args.cmd != "status":
            raise UpdaterError(
                "在线切换、回滚与清理尚待完整下载验签和原生生命周期验收；请手动更新。",
                code="unsupported",
                exit_code=20,
            )
        if args.cmd == "status":
            tx = load_transaction(root)
            receipt = current_receipt(root)
            out = {
                "managed_root": str(root),
                "current": receipt,
                "transaction": tx,
                "maintenance": (root / "update" / "maintenance.json").exists(),
                "has_previous": (root / "previous").is_symlink(),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "recover":
            with exclusive_updater_lock(root):
                tx = recover_unfinished_transaction(root)
            print(json.dumps(tx, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "rollback":
            with exclusive_updater_lock(root):
                tx = rollback_to_previous(root)
            print(json.dumps(tx, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "prune":
            with exclusive_updater_lock(root):
                removed = prune_old_versions(root)
            print(json.dumps({"removed": removed}, ensure_ascii=False))
            return 0
        if args.cmd == "execute-pending":
            restart_cmd: list[str] | None = None
            if not args.no_restart and shutil.which("systemctl"):
                active = subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", "xsgent-web.service"],
                    check=False,
                )
                if active.returncode == 0:
                    restart_cmd = ["systemctl", "--user", "restart", "xsgent-web.service"]
            tx = execute_pending_transaction(
                root,
                health_url=args.health_url,
                restart_cmd=restart_cmd,
                writer_wait_timeout=args.writer_timeout,
            )
            print(json.dumps(tx, ensure_ascii=False, indent=2))
            return 0
    except UpdaterError as exc:
        print(
            json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False), file=sys.stderr
        )
        return exc.exit_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
