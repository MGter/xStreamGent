"""在线更新应用层编排：检查、验签、CAS 并发控制、幂等键与本机/远端授权（0046 U4，L3）。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from xsgent.app.update_lifecycle import (
    InstallInfo,
    detect_install_info,
    managed_root_dir,
    read_maintenance_state,
)

# 0046 U4 约定的 CLI 退出码
EXIT_OK = 0
EXIT_UPDATE_AVAILABLE = 10
EXIT_BUSY = 20
EXIT_VERIFY_FAILED = 21
EXIT_INSTALL_FAILED = 22
EXIT_ROLLED_BACK = 23
EXIT_RECOVERY_REQUIRED = 24

UPDATER_PROTOCOL_VERSION = 1
LATEST_RELEASE_API = "https://api.github.com/repos/MGter/xStreamGent/releases/latest"


class UpdateError(RuntimeError):
    """在线更新业务错误（携带稳定错误码与 CLI 退出码）。"""

    def __init__(self, message: str, *, code: str = "update_error", exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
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


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def is_loopback_ip(client_ip: str) -> bool:
    raw = client_ip.strip()
    if raw == "local-cli":
        return True
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return addr.is_loopback


def read_remote_update_policy(*, managed_root: Path | None = None) -> bool:
    """读取是否允许远端 Web 触发更新写操作（默认 False，仅本机 policy/env 可显式放开）。"""
    env_flag = os.environ.get("XSGENT_ALLOW_REMOTE_UPDATE", "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    root = managed_root_dir(managed_root)
    policy = _read_json(root / "update" / "policy.json")
    return bool(policy and policy.get("allow_remote_update") is True)


def authorize_update_mutation(
    client_ip: str,
    *,
    managed_root: Path | None = None,
) -> tuple[bool, str]:
    """区分本机回环与远端来源的更新写操作权限（0046 审核项 5）。"""
    if is_loopback_ip(client_ip):
        return True, "loopback"
    if read_remote_update_policy(managed_root=managed_root):
        return True, "remote_policy_enabled"
    return (
        False,
        "远端访问默认仅可查看更新状态；请在本机终端执行 `xsgent update install`，"
        "或在受管目录 policy.json 中显式开启 allow_remote_update。",
    )


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def verify_signed_manifest(
    manifest: dict[str, Any],
    signature_doc: dict[str, Any],
    trusted_keys: dict[str, Any],
    *,
    min_release_sequence: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """离线校验 Ed25519 manifest 签名、协议兼容与单调 release_sequence。"""
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise UpdateError(
            "发布清单 schema_version 不受支持", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )
    if not isinstance(signature_doc, dict) or signature_doc.get("algorithm") != "ed25519":
        raise UpdateError(
            "发布签名格式或算法不受支持", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )
    key_id = str(manifest.get("key_id") or "")
    if not key_id or signature_doc.get("key_id") != key_id:
        raise UpdateError(
            "签名 key_id 与 manifest 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )

    min_proto = manifest.get("minimum_updater_protocol", 1)
    if (
        isinstance(min_proto, bool)
        or not isinstance(min_proto, int)
        or min_proto > UPDATER_PROTOCOL_VERSION
    ):
        raise UpdateError(
            f"当前更新器协议版本 {UPDATER_PROTOCOL_VERSION} 低于要求 {min_proto}，请先手动升级",
            code="protocol_too_old",
            exit_code=EXIT_VERIFY_FAILED,
        )

    seq = manifest.get("release_sequence")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise UpdateError(
            "release_sequence 不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )
    if min_release_sequence is not None and seq < min_release_sequence:
        raise UpdateError(
            f"检测到版本回退/重放（release_sequence={seq} < {min_release_sequence}）",
            code="downgrade_blocked",
            exit_code=EXIT_VERIFY_FAILED,
        )

    keys = trusted_keys.get("keys") if isinstance(trusted_keys, dict) else None
    if not isinstance(keys, list):
        raise UpdateError(
            "trusted_keys.json 缺少 keys 列表", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )
    matched: dict[str, Any] | None = None
    for item in keys:
        if isinstance(item, dict) and item.get("key_id") == key_id:
            matched = item
            break
    if matched is None:
        raise UpdateError(
            f"未受信任的签名公钥：{key_id}", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )
    if matched.get("status") != "active":
        raise UpdateError(
            f"签名公钥未激活（{key_id}: {matched.get('status')}）",
            code="verify_failed",
            exit_code=EXIT_VERIFY_FAILED,
        )
    not_after = matched.get("not_after")
    if isinstance(not_after, str) and not_after.strip():
        check_now = now or datetime.now(UTC)
        expiry = datetime.fromisoformat(not_after.replace("Z", "+00:00"))
        if check_now > expiry:
            raise UpdateError(
                f"签名公钥已过期：{key_id}", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )

    payload = _canonical_json_bytes(manifest)
    digest = hashlib.sha256(payload).hexdigest()
    if signature_doc.get("manifest_sha256") != digest:
        raise UpdateError(
            "manifest 内容摘要与签名不一致", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        )

    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519

        pub_raw = base64.b64decode(str(matched.get("public_key_b64") or "").strip(), validate=True)
        sig_raw = base64.b64decode(
            str(signature_doc.get("signature_b64") or "").strip(), validate=True
        )
        pub = ed25519.Ed25519PublicKey.from_public_bytes(pub_raw)
        pub.verify(sig_raw, payload)
    except Exception as exc:
        raise UpdateError(
            "Ed25519 离线签名验证失败", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
        ) from exc
    return matched


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


def _latest_release_metadata() -> dict[str, Any] | None:
    """只读官方 API；只使用宿主配置的 HTTPS 代理、不跟随重定向、不上传模型凭据。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(), _NoRedirect())
    request = urllib.request.Request(
        LATEST_RELEASE_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "xStreamGent-update-check"},
    )
    try:
        with opener.open(request, timeout=10) as resp:
            data = _read_bounded_json(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise UpdateError(f"发布查询失败（HTTP {exc.code}）", code="network_error") from exc
    except (OSError, ValueError) as exc:
        raise UpdateError("无法查询 GitHub 正式发布", code="network_error") from exc
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
    ):
        raise UpdateError("正式发布元数据格式异常", code="verify_failed")
    return data


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from urllib.parse import urlparse

        p = urlparse(newurl)
        if (
            p.scheme != "https"
            or p.hostname
            not in {
                "github.com",
                "objects.githubusercontent.com",
                "release-assets.githubusercontent.com",
            }
            or p.username
            or p.password
            or p.port not in (None, 443)
        ):
            raise UpdateError("拒绝非受信发布地址", code="verify_failed")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Proxy-authorization")
            redirected.remove_header("Authorization")
        return redirected


def _signed_metadata(tag: str) -> tuple[dict, dict]:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise UpdateError("非法正式 tag", code="verify_failed")
    base = f"https://github.com/MGter/xStreamGent/releases/download/{tag}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(), _ReleaseRedirect())
    try:
        with opener.open(f"{base}/release-manifest.json", timeout=10) as response:
            manifest = _read_bounded_json(response)
        with opener.open(f"{base}/release-manifest.json.sig", timeout=10) as response:
            signature = _read_bounded_json(response)
    except (OSError, ValueError) as exc:
        raise UpdateError("发布签名清单下载失败", code="network_error") from exc
    if (
        not isinstance(manifest, dict)
        or not isinstance(signature, dict)
        or manifest.get("tag") != tag
    ):
        raise UpdateError("发布签名清单不匹配", code="verify_failed")
    return manifest, signature


def _serialize_mutation(method):
    @wraps(method)
    def serialized(self, *args, **kwargs):
        # The production supervisor and the RPC share the same filesystem lock.
        # Unmanaged/read-only status performs no filesystem mutation.
        if self.verified_lifecycle or not self.install_info().update_supported:
            return method(self, *args, **kwargs)
        import fcntl

        path = self.root / "update/lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError("已有升级正在执行", code="busy", exit_code=EXIT_BUSY) from exc
            return method(self, *args, **kwargs)
        finally:
            os.close(fd)

    return serialized


def _read_bounded_json(resp: Any) -> Any:
    limit = 1024 * 1024
    body = resp.read(limit + 1)
    if len(body) > limit:
        raise ValueError("发布元数据超过大小限制")
    return json.loads(body.decode("utf-8"))


def _default_tx() -> dict[str, Any]:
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


@dataclass
class UpdateService:
    """0046 在线更新应用服务（供 Web ops 与 CLI 共用）。"""

    managed_root: Path | None = None
    executable: str | Path | None = None
    # Only injected by isolated protocol tests; never configurable via RPC or environment.
    verified_lifecycle: bool = False

    @property
    def root(self) -> Path:
        return managed_root_dir(self.managed_root)

    def install_info(self) -> InstallInfo:
        return detect_install_info(
            managed_root=self.root,
            executable=self.executable,
            verified_lifecycle=self.verified_lifecycle,
        )

    def _load_tx(self) -> dict[str, Any]:
        tx = _read_json(self.root / "update" / "transaction.json")
        return tx if tx is not None else _default_tx()

    def _save_tx(self, tx: dict[str, Any], *, bump_revision: bool = True) -> dict[str, Any]:
        updated = dict(tx)
        if bump_revision:
            updated["state_revision"] = int(updated.get("state_revision", 0)) + 1
        updated["updated_at"] = _utc_now_iso()
        _atomic_write_json(self.root / "update" / "transaction.json", updated)
        return updated

    def status(self, *, client_ip: str = "127.0.0.1") -> dict[str, Any]:
        info = self.install_info()
        tx = self._load_tx()
        maint = read_maintenance_state(managed_root=self.root)
        can_mutate, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        return {
            "install": info.to_dict(),
            "state": str(tx.get("state") or "idle"),
            "stateRevision": int(tx.get("state_revision") or 0),
            "operationId": str(tx.get("operation_id") or ""),
            "pendingAction": str(tx.get("pending_action") or ""),
            "candidate": tx.get("candidate"),
            "targetVersion": str(tx.get("target_version") or ""),
            "targetTag": str(tx.get("target_tag") or ""),
            "stagedVersionDir": str(tx.get("staged_version_dir") or ""),
            "lastError": tx.get("last_error"),
            "maintenance": maint.to_dict(),
            "hasPrevious": (self.root / "previous").is_symlink(),
            "canMutate": bool(info.update_supported and can_mutate),
            "mutationBlockedReason": (
                info.reason if not info.update_supported else ("" if can_mutate else auth_reason)
            ),
            "updatedAt": str(tx.get("updated_at") or ""),
        }

    @_serialize_mutation
    def check(
        self,
        *,
        manifest: dict[str, Any] | None = None,
        signature: dict[str, Any] | None = None,
        trusted_keys: dict[str, Any] | None = None,
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """检查最新版本并离线验签，把候选版本快照持久化进 transaction.json。"""
        info = self.install_info()
        if (
            manifest is None
            and signature is None
            and not self.verified_lifecycle
            and not info.update_supported
        ):
            data = _latest_release_metadata()
            result = self.status(client_ip=client_ip)
            result["releaseFound"] = data is not None
            result["updateAvailable"] = False
            result["candidate"] = None
            if data is not None:
                tag = data.get("tag_name")
                if not isinstance(tag, str) or not tag.startswith("v"):
                    raise UpdateError("正式发布 tag 无效", code="verify_failed")
                try:
                    candidate_version = Version(tag[1:])
                    current_version = Version(info.version)
                except InvalidVersion as exc:
                    raise UpdateError("正式发布版本号无效", code="verify_failed") from exc
                if candidate_version.is_prerelease:
                    raise UpdateError("不接受预发布版本", code="verify_failed")
                result["updateAvailable"] = candidate_version > current_version
                result["candidate"] = {
                    "version": str(candidate_version),
                    "tag": tag,
                    "publishedAt": data.get("published_at"),
                    "verified": False,
                }
            # informational metadata only; never create an install candidate receipt.
            return result
        if manifest is None or signature is None:
            release = _latest_release_metadata()
            if release is None:
                return {
                    **self.status(client_ip=client_ip),
                    "releaseFound": False,
                    "updateAvailable": False,
                    "candidate": None,
                }
            tag = release.get("tag_name")
            if not isinstance(tag, str):
                raise UpdateError("发布 tag 无效", code="verify_failed")
            manifest, signature = _signed_metadata(tag)

        if not isinstance(manifest, dict) or not isinstance(signature, dict):
            raise UpdateError(
                "发布清单或签名内容不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )

        keys_doc = trusted_keys or _read_json(self.root / "bootstrap" / "trusted_keys.json")
        if keys_doc is None:
            raise UpdateError(
                "找不到受管目录中的 bootstrap/trusted_keys.json",
                code="verify_failed",
                exit_code=EXIT_VERIFY_FAILED,
            )

        tx = self._load_tx()
        min_seq = int(tx.get("target_sequence") or 0) or None
        verify_signed_manifest(manifest, signature, keys_doc, min_release_sequence=min_seq)

        if manifest.get("repository") != "MGter/xStreamGent":
            raise UpdateError("发布仓库不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED)
        if not self.verified_lifecycle and manifest.get("repository_id") != 1511464444:
            raise UpdateError(
                "发布仓库 ID 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        if manifest.get("channel") != info.channel:
            raise UpdateError("发布通道不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED)
        candidate_version = str(manifest.get("version") or "")
        try:
            candidate = Version(candidate_version)
            current = Version(info.version)
        except InvalidVersion as exc:
            raise UpdateError(
                "版本号不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            ) from exc
        if manifest.get("tag") != f"v{candidate_version}" or candidate.is_prerelease:
            raise UpdateError(
                "正式发布版本与 tag 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        update_available = candidate > current
        if info.update_supported and not self.verified_lifecycle and update_available:
            high = _read_json(self.root / "update/high-water.json") or {}
            if int(manifest.get("release_sequence", 0)) <= int(high.get("sequence", 0)):
                raise UpdateError("已回滚/已处理过该发行，请等待更新版本", code="downgrade_blocked")
            compatibility = manifest.get("data_compatibility")
            if (
                not isinstance(compatibility, dict)
                or compatibility.get("downgrade_safe_to") != info.version
            ):
                raise UpdateError("新版本未验证与当前版本的双向数据兼容", code="incompatible_data")
        candidate_snapshot = {
            "version": candidate_version,
            "tag": str(manifest["tag"]),
            "commit": str(manifest["commit"]),
            "channel": str(manifest["channel"]),
            "releaseSequence": int(manifest["release_sequence"]),
            "publishedAt": str(manifest["published_at"]),
            "keyId": str(manifest["key_id"]),
            "verified": True,
            "assets": list(manifest.get("assets") or []),
            "checkedAt": _utc_now_iso(),
        }
        if info.update_supported and tx.get("state") in (
            "idle",
            "available",
            "committed",
            "rolled_back",
        ):
            tx["candidate"] = candidate_snapshot
            tx["manifest"] = manifest
            tx["signature"] = signature
            tx["state"] = "available" if update_available else "idle"
            tx["last_error"] = None
            self._save_tx(tx)

        result = self.status(client_ip=client_ip)
        result["updateAvailable"] = update_available
        result["candidate"] = candidate_snapshot
        return result

    @_serialize_mutation
    def request_install(
        self,
        *,
        target_tag: str,
        expected_revision: int,
        operation_id: str,
        client_ip: str = "127.0.0.1",
        trigger_systemd: bool = True,
    ) -> dict[str, Any]:
        """校验授权、CAS 与候选快照绑定后，将安装事务交给监督器。"""
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持在线更新", code="unsupported", exit_code=1
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)

        op_id = operation_id.strip()
        if not op_id:
            raise UpdateError("缺少 operationId", code="invalid_argument", exit_code=1)

        tx = self._load_tx()
        # 幂等重放：相同 operation_id 直接返回当前事务状态
        if tx.get("operation_id") == op_id and tx.get("pending_action") == "install":
            out = self.status(client_ip=client_ip)
            out["idempotentReplay"] = True
            return out

        current_rev = int(tx.get("state_revision") or 0)
        if current_rev != expected_revision:
            raise UpdateError(
                f"更新状态已变更（期望 rev={expected_revision}，当前={current_rev}），请刷新后重试",
                code="revision_conflict",
                exit_code=EXIT_BUSY,
            )

        if tx.get("pending_action") or tx.get("state") not in ("available", "staged"):
            raise UpdateError(
                f"当前状态 {tx.get('state')} 不允许发起安装",
                code="invalid_state",
                exit_code=EXIT_BUSY,
            )

        candidate = tx.get("candidate")
        if not isinstance(candidate, dict) or str(candidate.get("tag") or "") != target_tag.strip():
            raise UpdateError(
                f"目标版本 {target_tag} 与已验签候选快照不匹配，请重新检查更新",
                code="candidate_mismatch",
                exit_code=EXIT_VERIFY_FAILED,
            )

        if Version(str(candidate.get("version"))) <= Version(info.version):
            raise UpdateError("目标不是更高的正式版本", code="verify_failed")
        tx["operation_id"] = op_id
        tx["state"] = "checking"
        tx["from_version"] = info.version
        tx["target_version"] = str(candidate.get("version") or "")
        tx["target_tag"] = str(candidate.get("tag") or "")
        tx["target_commit"] = str(candidate.get("commit") or "")
        tx["target_sequence"] = int(candidate.get("releaseSequence") or 0)
        tx["pending_action"] = "install"
        tx["started_at"] = _utc_now_iso()
        tx["last_error"] = None
        self._save_tx(tx)

        trigger_info = (
            {"triggered": True, "mode": "supervisor", "reason": ""}
            if trigger_systemd and not self.verified_lifecycle
            else {"triggered": False, "mode": "deferred", "reason": ""}
        )
        out = self.status(client_ip=client_ip)
        out["trigger"] = trigger_info
        return out

    @_serialize_mutation
    def request_cancel(
        self,
        *,
        expected_revision: int,
        operation_id: str,
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """取消尚未进入 switching 的待执行更新。"""
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持在线更新", code="unsupported", exit_code=1
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)

        tx = self._load_tx()
        current_rev = int(tx.get("state_revision") or 0)
        if current_rev != expected_revision:
            raise UpdateError(
                f"更新状态已变更（期望 revision={expected_revision}，当前={current_rev}）",
                code="revision_conflict",
                exit_code=EXIT_BUSY,
            )
        if not self.verified_lifecycle and tx.get("operation_id") != operation_id.strip():
            raise UpdateError("取消请求与当前事务不匹配", code="revision_conflict")
        if tx.get("state") in ("switching", "starting", "health_check", "rollback"):
            raise UpdateError(
                "更新已进入不可取消的切换/探活阶段", code="cannot_cancel", exit_code=EXIT_BUSY
            )

        tx["pending_action"] = ""
        tx["operation_id"] = operation_id.strip() or str(tx.get("operation_id") or "")
        tx["state"] = "idle"
        self._save_tx(tx)
        return self.status(client_ip=client_ip)

    @_serialize_mutation
    def request_rollback(
        self,
        *,
        expected_revision: int,
        operation_id: str,
        client_ip: str = "127.0.0.1",
        trigger_systemd: bool = True,
    ) -> dict[str, Any]:
        """请求监督器回滚到 previous 版本。"""
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持在线回滚", code="unsupported", exit_code=1
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)
        if not (self.root / "previous").is_symlink():
            raise UpdateError(
                "没有可回滚的上一版本（previous 不存在）",
                code="no_previous",
                exit_code=EXIT_RECOVERY_REQUIRED,
            )

        op_id = operation_id.strip()
        if not op_id:
            raise UpdateError("缺少 operationId", code="invalid_argument", exit_code=1)

        tx = self._load_tx()
        if tx.get("operation_id") == op_id and tx.get("pending_action") == "rollback":
            out = self.status(client_ip=client_ip)
            out["idempotentReplay"] = True
            return out

        current_rev = int(tx.get("state_revision") or 0)
        if current_rev != expected_revision:
            raise UpdateError(
                f"更新状态已变更（期望 revision={expected_revision}，当前={current_rev}）",
                code="revision_conflict",
                exit_code=EXIT_BUSY,
            )

        if tx.get("pending_action"):
            raise UpdateError("已有升级事务", code="busy", exit_code=EXIT_BUSY)
        tx["operation_id"] = op_id
        tx["pending_action"] = "rollback"
        tx["state"] = "checking"
        tx["last_error"] = None
        self._save_tx(tx)

        trigger_info = (
            {"triggered": True, "mode": "supervisor", "reason": ""}
            if trigger_systemd and not self.verified_lifecycle
            else {"triggered": False, "mode": "deferred", "reason": ""}
        )
        out = self.status(client_ip=client_ip)
        out["trigger"] = trigger_info
        return out
