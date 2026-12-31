"""在线更新应用层编排：检查、验签、CAS 并发控制、幂等键与本机/远端授权（0046 U4，L3）。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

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
RELEASES_LIST_API = "https://api.github.com/repos/MGter/xStreamGent/releases?per_page=20"
BRANCHES_LIST_API = "https://api.github.com/repos/MGter/xStreamGent/branches?per_page=100"
OFFICIAL_HTTPS_REMOTE = "https://github.com/MGter/xStreamGent.git"
DEV_CHECK_SOURCES = ("github_api", "git_ls_remote")
_STABLE_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
_PREVIEW_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+-preview\.[0-9A-Za-z.-]+$")
_DEV_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SUPERVISOR_FEATURES = "channels-v2"
_SUPERVISOR_DEV_BRANCHES_PROTOCOL = "branch-v1"
_CANCEL_PROTOCOL = "intent-v1"
_CANCEL_STATES = frozenset(
    {"checking", "downloading", "verifying", "preparing", "staged", "waiting_idle", "draining"}
)

_IDLE_STATES = ("idle", "available", "committed", "rolled_back", "staged")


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


def _cancel_requested(root: Path, tx: dict[str, Any]) -> bool:
    # Single small mailbox, bound to a fresh generation, never a second transaction.
    if not tx.get("pending_action"):
        return False
    generation = tx.get("cancel_generation")
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        return False
    try:
        if not hasattr(os, "getuid"):
            return False
        fd = os.open(
            root / "update/cancel-intent.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                return False
            raw = stream.read(4097)
        if len(raw) > 4096:
            return False
        intent = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(intent, dict):
        return False
    requested = intent.get("requested_revision")
    return (
        intent.get("schema_version") == 1
        and intent.get("operation_id") == tx.get("operation_id")
        and intent.get("generation") == generation
        and type(requested) is int
        and 0 <= requested <= int(tx.get("state_revision") or 0)
    )


def _write_cancel_intent(root: Path, tx: dict[str, Any]) -> None:
    _atomic_write_json(
        root / "update/cancel-intent.json",
        {
            "schema_version": 1,
            "operation_id": tx["operation_id"],
            "generation": tx["cancel_generation"],
            "requested_revision": int(tx["state_revision"]),
        },
    )
    fd = os.open(root / "update", os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
        or min_proto <= 0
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


def normalize_update_proxy_url(value: str | None) -> str:
    """校验并规范化更新用 HTTP(S) 代理 URL（禁止内嵌凭据、路径/查询串或控制字符）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if (
        len(raw) > 256
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
        or any(ch in raw for ch in ("@", "?", "#", "%", "\\"))
    ):
        raise UpdateError(
            "代理 URL 格式不合法（仅支持无凭据的 http:// 或 https:// host:port）",
            code="invalid_proxy",
            exit_code=1,
        )
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise UpdateError(
            "代理 URL 端口不合法（仅支持 http:// 或 https:// host:port）",
            code="invalid_proxy",
            exit_code=1,
        ) from exc
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.path not in {"", "/"}
        or not host
        or port is None
        or port == 0
    ):
        raise UpdateError(
            "代理 URL 需为完整的 http://host:port 或 https://host:port（不含凭据和路径）",
            code="invalid_proxy",
            exit_code=1,
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise UpdateError("更新代理必须使用本机回环 IP", code="invalid_proxy") from exc
    if not ip.is_loopback:
        raise UpdateError("更新代理必须使用本机回环 IP", code="invalid_proxy")
    authority = f"[{ip}]" if ip.version == 6 else str(ip)
    return f"{parsed.scheme}://{authority}:{port}"


def _proxy_handler(proxy_url: str = "") -> urllib.request.ProxyHandler:
    normalized = normalize_update_proxy_url(proxy_url)
    if normalized:
        return urllib.request.ProxyHandler({"http": normalized, "https": normalized})
    return urllib.request.ProxyHandler()


def _sanitize_error_snippet(text: str, *, limit: int = 160) -> str:
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(text or ""))
    collapsed = " ".join(cleaned.split()).strip()
    if len(collapsed) > limit:
        return collapsed[: limit - 1] + "…"
    return collapsed


def _format_github_http_error(
    action: str,
    exc: urllib.error.HTTPError,
    *,
    suggest_git_ls_remote: bool = False,
) -> str:
    headers = exc.headers
    remaining = ""
    reset_raw = ""
    if headers is not None:
        remaining = str(headers.get("X-RateLimit-Remaining") or "").strip()
        reset_raw = str(headers.get("X-RateLimit-Reset") or "").strip()

    body_message = ""
    try:
        raw_body = exc.read(8192)
    except OSError:
        raw_body = b""
    if raw_body:
        text = raw_body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                body_message = _sanitize_error_snippet(parsed["message"])
        except ValueError:
            body_message = _sanitize_error_snippet(text)

    is_rate_limited = exc.code in (403, 429) and (
        remaining == "0" or "rate limit" in body_message.lower()
    )
    if is_rate_limited:
        reset_note = ""
        if reset_raw.isdigit():
            try:
                reset_dt = datetime.fromtimestamp(int(reset_raw), tz=UTC).astimezone()
                now_local = datetime.now(UTC).astimezone()
                fmt = "%H:%M" if reset_dt.date() == now_local.date() else "%m-%d %H:%M"
                reset_note = f"，将于 {reset_dt.strftime(fmt)} 重置"
            except (OSError, OverflowError, ValueError):
                reset_note = ""
        hint = "；可切换非 API 途径 git ls-remote" if suggest_git_ls_remote else ""
        return f"{action}（HTTP {exc.code}：GitHub API 限流，未认证配额已用尽{reset_note}{hint}）"

    if body_message:
        return f"{action}（HTTP {exc.code}：{body_message}）"
    return f"{action}（HTTP {exc.code}）"


def _latest_release_metadata(*, proxy_url: str = "") -> dict[str, Any] | None:
    """只读官方 API；支持可选代理 URL 或宿主配置代理、不跟随重定向、不上传模型凭据。"""
    opener = urllib.request.build_opener(_proxy_handler(proxy_url), _NoRedirect())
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
        raise UpdateError(
            _format_github_http_error("发布查询失败", exc), code="network_error"
        ) from exc
    except (OSError, ValueError) as exc:
        raise UpdateError("无法查询 GitHub 正式发布", code="network_error") from exc
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
    ):
        raise UpdateError("正式发布元数据格式异常", code="verify_failed")
    return data


def _latest_preview_release_metadata(*, proxy_url: str = "") -> dict[str, Any] | None:
    """只读官方 Releases 列表，筛选最新非草稿且符合 preview tag 规范的签名预发布。"""
    opener = urllib.request.build_opener(_proxy_handler(proxy_url), _NoRedirect())
    request = urllib.request.Request(
        RELEASES_LIST_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "xStreamGent-update-check"},
    )
    try:
        with opener.open(request, timeout=10) as resp:
            data = _read_bounded_json(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise UpdateError(
            _format_github_http_error("预览版查询失败", exc), code="network_error"
        ) from exc
    except (OSError, ValueError) as exc:
        raise UpdateError("无法查询 GitHub 预览版发布", code="network_error") from exc
    if not isinstance(data, list):
        raise UpdateError("预览版发布元数据格式异常", code="verify_failed")
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("draft") is not False or item.get("prerelease") is not True:
            continue
        tag = item.get("tag_name")
        if isinstance(tag, str) and _PREVIEW_TAG_RE.fullmatch(tag):
            return item
    return None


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


def _signed_metadata(
    tag: str, *, channel: str = "stable", proxy_url: str = ""
) -> tuple[dict, dict]:
    pattern = _PREVIEW_TAG_RE if channel == "preview" else _STABLE_TAG_RE
    if not pattern.fullmatch(tag):
        raise UpdateError(f"非法 {channel} 发布 tag", code="verify_failed")
    base = f"https://github.com/MGter/xStreamGent/releases/download/{tag}"
    opener = urllib.request.build_opener(_proxy_handler(proxy_url), _ReleaseRedirect())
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


_VERSION_DIR_RE = re.compile(r"^[0-9A-Za-z._-]+$")


def _version_tuple(value: Any) -> tuple[int, ...]:
    nums = [int(part) for part in re.findall(r"\d+", str(value or ""))]
    return tuple(nums) if nums else (0,)


def _has_venv_python(version_dir: Path) -> bool:
    return (version_dir / ".venv" / "bin" / "python").is_file() or (
        version_dir / ".venv" / "Scripts" / "python.exe"
    ).is_file()


def _safe_pointer_target(root: Path, pointer: str) -> Path | None:
    link = root / pointer
    if not link.is_symlink():
        return None
    try:
        versions_root = (root / "versions").resolve()
        target = link.resolve()
        if target.parent != versions_root or not target.is_dir():
            return None
        return target
    except OSError:
        return None


def _list_installed_versions(root: Path) -> list[dict[str, Any]]:
    versions_dir = root / "versions"
    if not versions_dir.is_dir():
        return []
    try:
        versions_root = versions_dir.resolve()
    except OSError:
        return []

    current_target = _safe_pointer_target(root, "current")
    previous_target = _safe_pointer_target(root, "previous")
    current_receipt = (
        _read_json(current_target / "install-receipt.json") if current_target else None
    )
    current_version = str((current_receipt or {}).get("version") or "")
    rollback_safe_to = str((current_receipt or {}).get("rollback_safe_to") or "")

    items: list[dict[str, Any]] = []
    for child in versions_dir.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if not _VERSION_DIR_RE.fullmatch(child.name) or ".." in child.name:
            continue
        try:
            resolved = child.resolve()
            if resolved.parent != versions_root:
                continue
        except OSError:
            continue
        receipt = _read_json(resolved / "install-receipt.json")
        if not isinstance(receipt, dict) or not _has_venv_python(resolved):
            continue
        ver = str(receipt.get("version") or "").strip()
        if not ver:
            continue
        tag = str(receipt.get("tag") or f"v{ver}")
        is_current = current_target is not None and resolved == current_target
        is_previous = previous_target is not None and resolved == previous_target
        current_channel = (current_receipt or {}).get("channel", "stable")
        target_channel = receipt.get("channel", "stable")
        switch_safe = bool(
            is_current
            or (
                current_channel != "dev"
                and target_channel != "dev"
                and (
                    (
                        is_previous
                        and rollback_safe_to == ver
                        and (current_receipt or {}).get("rollback_safe_dir", child.name)
                        == child.name
                    )
                    or (
                        current_channel == target_channel == "stable"
                        and receipt.get("rollback_safe_to") == current_version
                        and _version_tuple(ver) > _version_tuple(current_version)
                    )
                )
            )
        )
        items.append(
            {
                "dir": child.name,
                "version": ver,
                "tag": tag,
                "channel": str(receipt.get("channel") or "stable"),
                "branch": str(receipt.get("branch") or ""),
                "commit": str(receipt.get("commit") or "")[:8],
                "installedAt": str(receipt.get("installed_at") or ""),
                "isCurrent": is_current,
                "isPrevious": is_previous,
                "switchSafe": switch_safe,
            }
        )
    items.sort(key=lambda item: (_version_tuple(item["version"]), item["dir"]), reverse=True)
    return items


_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _detect_git_dev_repo() -> Path | None:
    try:
        repo_root = Path(__file__).resolve().parents[3]
        if (repo_root / "pyproject.toml").is_file() and (repo_root / ".git").exists():
            return repo_root
    except OSError:
        return None
    return None


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout: float = 15.0,
    proxy_url: str = "",
) -> subprocess.CompletedProcess[str]:
    # Reuse the kernel's existing credential/filter/hooks/transport boundary.
    # The editable checkout does not perform network Git operations inside Web.
    from xsgent.agent.git_state import run_internal_git

    del proxy_url
    try:
        return run_internal_git(repo_root, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="Git query unavailable")


def normalize_dev_branch(branch: str | None) -> str:
    """校验并规范化远端 Git 分支名（允许 feat/xxx 等合法分支，阻断选项注入与路径穿越）。"""
    raw = str(branch or "").strip()
    if not raw:
        return "master"
    if (
        len(raw) > 128
        or raw.startswith("refs/")
        or not _DEV_BRANCH_RE.fullmatch(raw)
        or ".." in raw
        or "//" in raw
        or raw.endswith("/")
        or raw.endswith(".")
        or raw.endswith(".lock")
    ):
        raise UpdateError("非法的 Git 分支名", code="invalid_argument", exit_code=1)
    for seg in raw.split("/"):
        if not seg or seg.startswith(".") or seg.endswith(".lock"):
            raise UpdateError("非法的 Git 分支名", code="invalid_argument", exit_code=1)
    return raw


def _run_public_git_ls_remote(
    *args: str, proxy_url: str = "", action_label: str = "查询远端提交"
) -> str:
    """以隔离环境运行官方 HTTPS git ls-remote，不读取本地配置或凭据。"""
    from xsgent.winconsole import hidden_window_kwargs

    normalized_proxy = normalize_update_proxy_url(proxy_url)
    git_exe = shutil.which("git")
    if not git_exe:
        raise UpdateError(
            "未找到 git 命令，无法通过 git ls-remote 查询", code="dev_check_failed"
        )

    env: dict[str, str] = {}
    for key in (
        "PATH",
        "LANG",
        "LC_ALL",
        "SystemRoot",
        "WINDIR",
        "TEMP",
        "TMP",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    ):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"

    proxy_flags: list[str] = []
    if normalized_proxy:
        proxy_flags.extend(
            ["-c", f"http.proxy={normalized_proxy}", "-c", f"https.proxy={normalized_proxy}"]
        )
    else:
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "NO_PROXY",
            "no_proxy",
        ):
            val = os.environ.get(key)
            if val:
                env[key] = val

    cmd = [
        git_exe,
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.https.allow=always",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "credential.helper=",
        "-c",
        "http.followRedirects=false",
        *proxy_flags,
        "ls-remote",
        *args,
    ]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **hidden_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(
            f"git ls-remote {action_label}失败：{exc}", code="dev_check_failed"
        ) from exc

    if proc.returncode != 0:
        detail = _sanitize_error_snippet(proc.stderr or proc.stdout or "")
        msg = (
            f"git ls-remote {action_label}失败：{detail}"
            if detail
            else f"git ls-remote {action_label}失败（退出码 {proc.returncode}）"
        )
        raise UpdateError(msg, code="dev_check_failed")
    return proc.stdout or ""


def _sort_dev_branches(branches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(branches, key=lambda b: (0 if b["name"] == "master" else 1, b["name"]))


def _list_dev_branches_via_api(*, proxy_url: str = "") -> list[dict[str, Any]]:
    req = urllib.request.Request(
        BRANCHES_LIST_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "xStreamGent-update-check",
        },
    )
    opener = urllib.request.build_opener(_proxy_handler(proxy_url), _NoRedirect())
    try:
        with opener.open(req, timeout=15) as resp:
            data = _read_bounded_json(resp)
    except urllib.error.HTTPError as exc:
        raise UpdateError(
            _format_github_http_error(
                "查询远端分支列表失败", exc, suggest_git_ls_remote=True
            ),
            code="dev_check_failed",
        ) from exc
    except (OSError, ValueError) as exc:
        raise UpdateError(f"查询远端分支列表失败：{exc}", code="dev_check_failed") from exc

    if not isinstance(data, list):
        raise UpdateError("远端分支列表响应格式无效", code="dev_check_failed")

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        if not isinstance(raw_name, str):
            continue
        try:
            name = normalize_dev_branch(raw_name)
        except UpdateError:
            continue
        if name in seen:
            continue
        commit_obj = entry.get("commit")
        sha = (
            str(commit_obj.get("sha") or "").strip().lower()
            if isinstance(commit_obj, dict)
            else ""
        )
        if not _FULL_SHA_RE.fullmatch(sha):
            continue
        seen.add(name)
        items.append(
            {
                "name": name,
                "sha": sha,
                "shortSha": sha[:7],
                "protected": bool(entry.get("protected")),
            }
        )
    return _sort_dev_branches(items)


def _list_dev_branches_via_git(*, proxy_url: str = "") -> list[dict[str, Any]]:
    stdout = _run_public_git_ls_remote(
        "--heads",
        "--",
        OFFICIAL_HTTPS_REMOTE,
        proxy_url=proxy_url,
        action_label="查询远端分支列表",
    )
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    prefix = "refs/heads/"
    for line in stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        sha = parts[0].strip().lower()
        ref = parts[1].strip()
        if not ref.startswith(prefix) or not _FULL_SHA_RE.fullmatch(sha):
            continue
        raw_name = ref[len(prefix) :]
        try:
            name = normalize_dev_branch(raw_name)
        except UpdateError:
            continue
        if name in seen:
            continue
        seen.add(name)
        items.append(
            {
                "name": name,
                "sha": sha,
                "shortSha": sha[:7],
                "protected": False,
            }
        )
    return _sort_dev_branches(items)


def _fetch_dev_branches(
    *, proxy_url: str = "", source: str = "github_api"
) -> list[dict[str, Any]]:
    src = _normalize_dev_check_source(source)
    if src == "git_ls_remote":
        return _list_dev_branches_via_git(proxy_url=proxy_url)
    return _list_dev_branches_via_api(proxy_url=proxy_url)


def _latest_master_commit(branch: str = "master", *, proxy_url: str = "") -> dict[str, Any]:
    br = normalize_dev_branch(branch)
    url = f"https://api.github.com/repos/MGter/xStreamGent/commits/{quote(br, safe='')}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "xStreamGent-update-check",
        },
    )
    opener = urllib.request.build_opener(_proxy_handler(proxy_url), _NoRedirect())
    try:
        with opener.open(req, timeout=15) as resp:
            data = _read_bounded_json(resp)
    except urllib.error.HTTPError as exc:
        raise UpdateError(
            _format_github_http_error(
                f"查询 {br} 最新提交失败", exc, suggest_git_ls_remote=True
            ),
            code="dev_check_failed",
        ) from exc
    except (OSError, ValueError) as exc:
        raise UpdateError(f"查询 {br} 最新提交失败：{exc}", code="dev_check_failed") from exc

    if not isinstance(data, dict):
        raise UpdateError("远端提交响应格式无效", code="dev_check_failed")
    sha = str(data.get("sha") or "").strip().lower()
    if not _FULL_SHA_RE.fullmatch(sha):
        raise UpdateError("远端提交 SHA 非法", code="dev_check_failed")
    raw_commit = data.get("commit")
    commit_obj = raw_commit if isinstance(raw_commit, dict) else {}
    msg = (
        str(commit_obj.get("message") or "").splitlines()[0].strip()
        if commit_obj.get("message")
        else ""
    )
    raw_committer = commit_obj.get("committer")
    committer = raw_committer if isinstance(raw_committer, dict) else {}
    committed_at = str(committer.get("date") or "")
    return {
        "branch": br,
        "sha": sha,
        "shortSha": sha[:7],
        "message": msg[:200],
        "committedAt": committed_at,
        "verified": False,
        "source": "github_api",
    }


def _latest_master_commit_via_git(
    branch: str = "master", *, proxy_url: str = ""
) -> dict[str, Any]:
    """通过非 API 的官方 HTTPS git ls-remote 获取指定分支 HEAD SHA（不占 REST API 限额）。"""
    br = normalize_dev_branch(branch)
    target_ref = f"refs/heads/{br}"
    stdout = _run_public_git_ls_remote(
        "--refs",
        "--",
        OFFICIAL_HTTPS_REMOTE,
        target_ref,
        proxy_url=proxy_url,
        action_label=f"查询 {br} 最新提交",
    )

    sha = ""
    for line in stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].strip() == target_ref:
            candidate = parts[0].strip().lower()
            if _FULL_SHA_RE.fullmatch(candidate):
                sha = candidate
                break
    if not sha:
        raise UpdateError(
            f"git ls-remote 未返回有效的 {br} 提交 SHA", code="dev_check_failed"
        )

    return {
        "branch": br,
        "sha": sha,
        "shortSha": sha[:7],
        "message": "",
        "committedAt": "",
        "verified": False,
        "source": "git_ls_remote",
    }


def _normalize_dev_check_source(source: str | None) -> str:
    raw = str(source or "github_api").strip().lower()
    if raw not in DEV_CHECK_SOURCES:
        raise UpdateError(
            "不支持的分支检查途径（仅支持 github_api / git_ls_remote）",
            code="invalid_argument",
            exit_code=1,
        )
    return raw


def _fetch_latest_master_commit(
    branch: str = "master", *, proxy_url: str = "", source: str = "github_api"
) -> dict[str, Any]:
    src = _normalize_dev_check_source(source)
    if src == "git_ls_remote":
        return _latest_master_commit_via_git(branch, proxy_url=proxy_url)
    return _latest_master_commit(branch, proxy_url=proxy_url)


def _inspect_git_dev(
    repo_root: Path | None,
    *,
    install_mode: str,
    can_mutate_ip: bool,
    auth_reason: str,
    fetch: bool = False,
    remote: str = "origin",
    branch: str = "master",
    proxy_url: str = "",
    source: str = "github_api",
) -> dict[str, Any]:
    if install_mode == "managed":
        return {
            "available": False,
            "mode": "managed_dev",
            "repoRoot": "",
            "branch": branch,
            "targetBranch": branch,
            "commit": "",
            "dirty": False,
            "behindCount": None,
            "recentCommits": [],
            "canSync": False,
            "blockedReason": "受管安装将通过独立版本目录部署开发版，不直接修改运行中的目录",
        }
    if repo_root is None:
        return {
            "available": False,
            "mode": "none",
            "repoRoot": "",
            "branch": "",
            "targetBranch": branch,
            "commit": "",
            "dirty": False,
            "behindCount": None,
            "recentCommits": [],
            "canSync": False,
            "blockedReason": "当前运行目录不是 Git 源码仓库，无法使用 Git 开发版同步",
        }
    if shutil.which("git") is None:
        return {
            "available": False,
            "mode": "none",
            "repoRoot": str(repo_root),
            "branch": "",
            "targetBranch": branch,
            "commit": "",
            "dirty": False,
            "behindCount": None,
            "recentCommits": [],
            "canSync": False,
            "blockedReason": "未找到 git 命令",
        }
    latest: dict[str, Any] | None = None
    if fetch:
        origin = _run_git(repo_root, ["remote", "get-url", remote])
        if origin.returncode != 0 or origin.stdout.strip() not in (
            "https://github.com/MGter/xStreamGent.git",
            "https://github.com/MGter/xStreamGent",
        ):
            raise UpdateError("Web 源码检查仅支持官方 HTTPS origin", code="untrusted_origin")
        latest = _fetch_latest_master_commit(branch, proxy_url=proxy_url, source=source)

    br_res = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    sha_res = _run_git(repo_root, ["rev-parse", "HEAD"])
    st_res = _run_git(repo_root, ["status", "--porcelain"])
    cur_branch = br_res.stdout.strip() if br_res.returncode == 0 else ""
    cur_commit = sha_res.stdout.strip() if sha_res.returncode == 0 else ""
    dirty = bool(st_res.stdout.strip()) if st_res.returncode == 0 else True

    behind_count: int | None = None
    recent_commits: list[dict[str, str]] = []
    ref = str(latest["sha"]) if latest else f"{remote}/{branch}"
    cnt_res = _run_git(repo_root, ["rev-list", "--count", f"HEAD..{ref}"])
    if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit():
        behind_count = int(cnt_res.stdout.strip())
    if latest and behind_count is None and latest["sha"] != cur_commit:
        recent_commits.append({"sha": latest["shortSha"], "message": latest["message"]})
    elif behind_count:
        log_res = _run_git(
            repo_root,
            ["log", "--max-count=8", "--pretty=format:%h%x09%s", f"HEAD..{ref}"],
        )
        if log_res.returncode == 0:
            for line in log_res.stdout.splitlines():
                parts = line.split("	", 1)
                if parts and parts[0].strip():
                    recent_commits.append(
                        {
                            "sha": parts[0].strip(),
                            "message": (parts[1] if len(parts) > 1 else "").strip()[:160],
                        }
                    )

    blocked_reason = ""
    if not can_mutate_ip:
        blocked_reason = auth_reason
    elif dirty:
        blocked_reason = "工作区存在未提交改动，禁止覆盖；请先 commit 或 stash"
    elif cur_branch != branch:
        blocked_reason = f"当前位于分支 {cur_branch or 'HEAD'}（仅允许在 {branch} 分支一键同步）"

    if not blocked_reason:
        blocked_reason = "源码工作树仅查询；停止服务后手动同步，或迁移受管安装使用一键更新。"
    return {
        "available": True,
        "mode": "git_worktree",
        "repoRoot": str(repo_root),
        "branch": cur_branch,
        "targetBranch": branch,
        "commit": cur_commit[:12],
        "remoteCommit": str(latest["sha"]) if latest else "",
        "dirty": dirty,
        "behindCount": behind_count,
        "recentCommits": recent_commits,
        "canSync": bool(not blocked_reason),
        "blockedReason": blocked_reason,
    }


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
    git_repo: Path | None = None

    @property
    def root(self) -> Path:
        return managed_root_dir(self.managed_root)

    def _git_repo_root(self) -> Path | None:
        if self.git_repo is not None:
            return self.git_repo
        return _detect_git_dev_repo()

    def install_info(self) -> InstallInfo:
        return detect_install_info(
            managed_root=self.root,
            executable=self.executable,
            verified_lifecycle=self.verified_lifecycle,
        )

    def _supports_channels(self) -> bool:
        return self.verified_lifecycle or (
            self.install_info().update_supported
            and os.environ.get("XSGENT_UPDATE_FEATURES") == _SUPERVISOR_FEATURES
        )

    def _supports_dev_branches(self) -> bool:
        return self.verified_lifecycle or (
            self._supports_channels()
            and os.environ.get("XSGENT_UPDATE_DEV_BRANCHES")
            == _SUPERVISOR_DEV_BRANCHES_PROTOCOL
        )

    def _require_channels(self) -> None:
        if not self._supports_channels():
            raise UpdateError(
                "当前固定 supervisor 不支持三渠道更新，请先按正式签名版本说明刷新 bootstrap",
                code="supervisor_upgrade_required",
            )

    def _current_receipt(self) -> dict[str, Any]:
        current = _safe_pointer_target(self.root, "current")
        return (_read_json(current / "install-receipt.json") or {}) if current else {}

    def _sequence_floor(self, channel: str) -> int:
        receipt = self._current_receipt()
        high = (
            _read_json(
                self.root
                / "update"
                / ("preview-high-water.json" if channel == "preview" else "high-water.json")
            )
            or {}
        )
        field = "preview_release_sequence" if channel == "preview" else "release_sequence"
        return max(int(receipt.get(field) or 0), int(high.get("sequence") or 0))

    def _candidate_available(
        self, manifest: dict[str, Any], info: InstallInfo, channel: str
    ) -> bool:
        try:
            version = Version(str(manifest["version"]))
            current = Version(info.version)
        except (KeyError, InvalidVersion) as exc:
            raise UpdateError("版本号不合法", code="verify_failed") from exc
        if channel == "stable":
            newer = version > current or (version == current and info.channel != "stable")
        else:
            newer = version >= current and manifest.get("commit") != self._current_receipt().get(
                "commit"
            )
        if not newer:
            return False
        if info.channel == "dev":
            raise UpdateError(
                "源码版无签名数据兼容声明；请先在本地版本列表确认切换风险", code="incompatible_data"
            )
        if int(manifest["release_sequence"]) <= self._sequence_floor(channel):
            return False
        if not self.verified_lifecycle or channel == "preview":
            compat = manifest.get("data_compatibility")
            if (
                not isinstance(compat, dict)
                or compat.get("downgrade_safe_to") != info.version
                or compat.get("sessions_schema") != 1
                or compat.get("settings_schema") != 1
                or (
                    channel == "preview"
                    and (
                        not _FULL_SHA_RE.fullmatch(
                            str(compat.get("downgrade_safe_to_commit") or "")
                        )
                        or compat.get("downgrade_safe_to_commit")
                        != self._current_receipt().get("commit")
                    )
                )
                or (
                    channel == "stable"
                    and info.channel == "preview"
                    and compat.get("downgrade_safe_to_commit")
                    != self._current_receipt().get("commit")
                )
            ):
                raise UpdateError("新版本未声明与当前版本的双向数据兼容", code="incompatible_data")
        return True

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
        current_receipt = self._current_receipt()
        previous = _safe_pointer_target(self.root, "previous")
        previous_receipt = _read_json(previous / "install-receipt.json") if previous else None
        rollback_safe = bool(
            previous
            and previous_receipt
            and current_receipt.get("rollback_safe_to") == previous_receipt.get("version")
            and current_receipt.get("rollback_safe_dir", previous.name) == previous.name
        )
        can_mutate, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        return {
            "install": info.to_dict(),
            "state": str(tx.get("state") or "idle"),
            "stateRevision": int(tx.get("state_revision") or 0),
            "operationId": str(tx.get("operation_id") or ""),
            "pendingAction": str(tx.get("pending_action") or ""),
            "cancelRequested": _cancel_requested(self.root, tx),
            "supportsCancelIntent": (
                info.update_supported
                and os.environ.get("XSGENT_UPDATE_CANCEL_PROTOCOL") == _CANCEL_PROTOCOL
            ),
            "candidate": tx.get("candidate"),
            "targetVersion": str(tx.get("target_version") or ""),
            "targetTag": str(tx.get("target_tag") or ""),
            "stagedVersionDir": str(tx.get("staged_version_dir") or ""),
            "lastError": tx.get("last_error"),
            "maintenance": maint.to_dict(),
            "hasPrevious": (self.root / "previous").is_symlink(),
            "rollbackSafe": rollback_safe or self.verified_lifecycle,
            "supportsChannels": self._supports_channels(),
            "supportsDevBranches": self._supports_dev_branches(),
            "currentChannel": info.channel,
            "currentBranch": str(current_receipt.get("branch") or ""),
            "currentCommit": str(current_receipt.get("commit") or ""),
            "installedVersions": _list_installed_versions(self.root),
            "previewCandidate": tx.get("preview_candidate"),
            "previewUpdateAvailable": bool(
                self._supports_channels()
                and isinstance(tx.get("preview_candidate"), dict)
                and tx["preview_candidate"].get("available") is True
                and tx["preview_candidate"].get("commit") != self._current_receipt().get("commit")
                and int(tx["preview_candidate"].get("releaseSequence") or 0)
                > self._sequence_floor("preview")
            ),
            "devCandidate": tx.get("dev_candidate"),
            "gitDev": _inspect_git_dev(
                self._git_repo_root(),
                install_mode=info.install_mode,
                can_mutate_ip=can_mutate,
                auth_reason=auth_reason,
            ),
            "canMutate": bool(info.update_supported and can_mutate),
            "mutationBlockedReason": (
                info.reason if not info.update_supported else ("" if can_mutate else auth_reason)
            ),
            "proxyUrl": str(tx.get("proxy_url") or ""),
            "updatedAt": str(tx.get("updated_at") or ""),
        }

    @_serialize_mutation
    def check(
        self,
        *,
        channel: str = "stable",
        manifest: dict[str, Any] | None = None,
        signature: dict[str, Any] | None = None,
        trusted_keys: dict[str, Any] | None = None,
        proxy_url: str = "",
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """检查最新版本并离线验签，支持 stable 与 preview 渠道。"""
        ch = str(channel or "stable").strip().lower()
        if ch not in ("stable", "preview"):
            raise UpdateError(
                "不支持的发布渠道（仅支持 stable / preview）", code="invalid_argument"
            )
        normalized_proxy = normalize_update_proxy_url(proxy_url)
        if (
            normalized_proxy
            and not is_loopback_ip(client_ip)
            and not read_remote_update_policy(managed_root=self.root)
        ):
            raise UpdateError("远端只读客户端不可指定代理", code="forbidden_remote")
        info = self.install_info()
        if ch == "preview":
            return self._check_preview(
                info=info,
                manifest=manifest,
                signature=signature,
                trusted_keys=trusted_keys,
                proxy_url=normalized_proxy,
                client_ip=client_ip,
            )
        if (
            manifest is None
            and signature is None
            and not self.verified_lifecycle
            and not info.update_supported
        ):
            data = (
                _latest_release_metadata(proxy_url=normalized_proxy)
                if normalized_proxy
                else _latest_release_metadata()
            )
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
            release = (
                _latest_release_metadata(proxy_url=normalized_proxy)
                if normalized_proxy
                else _latest_release_metadata()
            )
            if release is None:
                tx = self._load_tx()
                if (
                    info.update_supported
                    and not tx.get("pending_action")
                    and tx.get("state") in _IDLE_STATES
                ):
                    tx.update(candidate=None, manifest=None, signature=None, state="idle")
                    self._save_tx(tx)
                return {
                    **self.status(client_ip=client_ip),
                    "releaseFound": False,
                    "updateAvailable": False,
                    "candidate": None,
                }
            tag = release.get("tag_name")
            if not isinstance(tag, str):
                raise UpdateError("发布 tag 无效", code="verify_failed")
            manifest, signature = (
                _signed_metadata(tag, proxy_url=normalized_proxy)
                if normalized_proxy
                else _signed_metadata(tag)
            )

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
        min_seq = self._sequence_floor("stable") or None
        verify_signed_manifest(manifest, signature, keys_doc, min_release_sequence=min_seq)

        if manifest.get("repository") != "MGter/xStreamGent":
            raise UpdateError("发布仓库不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED)
        if not self.verified_lifecycle and manifest.get("repository_id") != 1511464444:
            raise UpdateError(
                "发布仓库 ID 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        if manifest.get("channel") != "stable":
            raise UpdateError("发布通道不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED)
        candidate_version = str(manifest.get("version") or "")
        if not _FULL_SHA_RE.fullmatch(str(manifest.get("commit") or "")):
            raise UpdateError("正式版 SHA 无效", code="verify_failed")
        try:
            candidate = Version(candidate_version)
            Version(info.version)
        except InvalidVersion as exc:
            raise UpdateError(
                "版本号不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            ) from exc
        if (
            manifest.get("tag") != f"v{candidate_version}"
            or not _STABLE_TAG_RE.fullmatch(f"v{candidate_version}")
            or candidate.is_prerelease
        ):
            raise UpdateError(
                "正式发布版本与 tag 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        update_available = self._candidate_available(manifest, info, "stable")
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
        if (
            info.update_supported
            and not tx.get("pending_action")
            and tx.get("state")
            in (
                "idle",
                "available",
                "committed",
                "rolled_back",
            )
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

    def _check_preview(
        self,
        *,
        info: InstallInfo,
        manifest: dict[str, Any] | None,
        signature: dict[str, Any] | None,
        trusted_keys: dict[str, Any] | None,
        proxy_url: str,
        client_ip: str,
    ) -> dict[str, Any]:
        if (
            manifest is None
            and signature is None
            and not self.verified_lifecycle
            and not info.update_supported
        ):
            data = (
                _latest_preview_release_metadata(proxy_url=proxy_url)
                if proxy_url
                else _latest_preview_release_metadata()
            )
            result = self.status(client_ip=client_ip)
            result["previewReleaseFound"] = data is not None
            result["previewUpdateAvailable"] = False
            result["previewCandidate"] = None
            if data is not None:
                tag = str(data.get("tag_name") or "")
                base_ver = tag.split("-preview.", 1)[0].lstrip("v")
                result["previewUpdateAvailable"] = True
                result["previewCandidate"] = {
                    "version": base_ver,
                    "tag": tag,
                    "channel": "preview",
                    "publishedAt": data.get("published_at"),
                    "verified": False,
                }
            return result

        if manifest is None or signature is None:
            release = (
                _latest_preview_release_metadata(proxy_url=proxy_url)
                if proxy_url
                else _latest_preview_release_metadata()
            )
            if release is None:
                tx = self._load_tx()
                if (
                    self._supports_channels()
                    and not tx.get("pending_action")
                    and tx.get("state") in _IDLE_STATES
                ):
                    tx.update(preview_candidate=None, preview_manifest=None, preview_signature=None)
                    self._save_tx(tx)
                return {
                    **self.status(client_ip=client_ip),
                    "previewReleaseFound": False,
                    "previewUpdateAvailable": False,
                    "previewCandidate": None,
                }
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not _PREVIEW_TAG_RE.fullmatch(tag):
                raise UpdateError("预览版 tag 无效", code="verify_failed")
            manifest, signature = (
                _signed_metadata(tag, channel="preview", proxy_url=proxy_url)
                if proxy_url
                else _signed_metadata(tag, channel="preview")
            )

        if not isinstance(manifest, dict) or not isinstance(signature, dict):
            raise UpdateError(
                "预览版清单或签名内容不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        keys_doc = trusted_keys or _read_json(self.root / "bootstrap" / "trusted_keys.json")
        if keys_doc is None:
            raise UpdateError(
                "找不到受管目录中的 bootstrap/trusted_keys.json",
                code="verify_failed",
                exit_code=EXIT_VERIFY_FAILED,
            )
        tx = self._load_tx()
        min_seq = self._sequence_floor("preview") or None
        verify_signed_manifest(manifest, signature, keys_doc, min_release_sequence=min_seq)

        if manifest.get("repository") != "MGter/xStreamGent":
            raise UpdateError("发布仓库不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED)
        if not self.verified_lifecycle and manifest.get("repository_id") != 1511464444:
            raise UpdateError(
                "发布仓库 ID 不匹配", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        if manifest.get("channel") != "preview":
            raise UpdateError(
                "发布通道不是 preview", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        tag = str(manifest.get("tag") or "")
        if not _PREVIEW_TAG_RE.fullmatch(tag):
            raise UpdateError(
                "预览版 tag 格式无效", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            )
        candidate_version = str(manifest.get("version") or "")
        try:
            Version(candidate_version)
        except InvalidVersion as exc:
            raise UpdateError(
                "预览版版本号不合法", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            ) from exc
        if not tag.startswith(f"v{candidate_version}-preview.") or not _STABLE_TAG_RE.fullmatch(
            f"v{candidate_version}"
        ):
            raise UpdateError("预览版 tag 与包版本不匹配", code="verify_failed")
        cand_commit = str(manifest.get("commit") or "").lower()
        if not _FULL_SHA_RE.fullmatch(cand_commit):
            raise UpdateError("预览版 SHA 无效", code="verify_failed")
        preview_available = self._candidate_available(manifest, info, "preview")

        candidate_snapshot = {
            "version": candidate_version,
            "tag": tag,
            "commit": cand_commit,
            "shortCommit": cand_commit[:7],
            "available": preview_available,
            "channel": "preview",
            "releaseSequence": int(manifest["release_sequence"]),
            "publishedAt": str(manifest["published_at"]),
            "keyId": str(manifest["key_id"]),
            "verified": True,
            "assets": list(manifest.get("assets") or []),
            "checkedAt": _utc_now_iso(),
        }
        if (
            self._supports_channels()
            and not tx.get("pending_action")
            and tx.get("state") in _IDLE_STATES
        ):
            tx["preview_candidate"] = candidate_snapshot
            tx["preview_manifest"] = manifest
            tx["preview_signature"] = signature
            tx["last_error"] = None
            self._save_tx(tx)
        result = self.status(client_ip=client_ip)
        result["previewReleaseFound"] = True
        result["previewUpdateAvailable"] = preview_available and self._supports_channels()
        result["previewCandidate"] = candidate_snapshot
        return result

    @_serialize_mutation
    def request_install(
        self,
        *,
        target_tag: str,
        expected_revision: int,
        operation_id: str,
        channel: str = "stable",
        proxy_url: str = "",
        client_ip: str = "127.0.0.1",
        trigger_systemd: bool = True,
    ) -> dict[str, Any]:
        """校验授权、CAS 与候选快照绑定后，将安装事务交给监督器（支持 stable / preview）。"""
        ch = str(channel or "stable").strip().lower()
        if ch not in ("stable", "preview"):
            raise UpdateError(
                "不支持的发布渠道（仅支持 stable / preview）", code="invalid_argument"
            )
        pending_action = "install_preview" if ch == "preview" else "install"
        normalized_proxy = normalize_update_proxy_url(proxy_url)
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持在线更新", code="unsupported", exit_code=1
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)

        op_id = operation_id.strip()
        if not op_id or len(op_id.encode("utf-8")) > 256:
            raise UpdateError("operationId 缺失或超长", code="invalid_argument", exit_code=1)

        tx = self._load_tx()
        # 幂等重放：相同 operation_id 直接返回当前事务状态
        if tx.get("operation_id") == op_id and tx.get("pending_action") == pending_action:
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

        if ch == "preview":
            self._require_channels()
            if tx.get("pending_action") or tx.get("state") not in _IDLE_STATES:
                raise UpdateError("已有升级事务", code="busy", exit_code=EXIT_BUSY)
            candidate = tx.get("preview_candidate")
            if (
                not isinstance(candidate, dict)
                or str(candidate.get("tag") or "") != target_tag.strip()
            ):
                raise UpdateError(
                    f"目标预览版 {target_tag} 与已验签预览快照不匹配，请重新检查预览版",
                    code="candidate_mismatch",
                    exit_code=EXIT_VERIFY_FAILED,
                )
            manifest = tx.get("preview_manifest")
            if not isinstance(manifest, dict) or not self._candidate_available(
                manifest, info, "preview"
            ):
                raise UpdateError("预览版已安装、已处理或不兼容", code="candidate_mismatch")
        else:
            if tx.get("pending_action") or tx.get("state") not in ("available", "staged"):
                raise UpdateError(
                    f"当前状态 {tx.get('state')} 不允许发起安装",
                    code="invalid_state",
                    exit_code=EXIT_BUSY,
                )
            candidate = tx.get("candidate")
            if (
                not isinstance(candidate, dict)
                or str(candidate.get("tag") or "") != target_tag.strip()
            ):
                raise UpdateError(
                    f"目标版本 {target_tag} 与已验签候选快照不匹配，请重新检查更新",
                    code="candidate_mismatch",
                    exit_code=EXIT_VERIFY_FAILED,
                )
            manifest = tx.get("manifest")
            if not isinstance(manifest, dict) or not self._candidate_available(
                manifest, info, "stable"
            ):
                raise UpdateError("目标不是可用的正式版本", code="verify_failed")

        tx["operation_id"] = op_id
        tx["cancel_generation"] = secrets.token_hex(16)
        tx["state"] = "checking"
        tx["from_version"] = info.version
        tx["from_version_dir"] = Path(info.current_dir).name
        tx["target_channel"] = ch
        tx["target_version"] = str(candidate.get("version") or "")
        tx["target_tag"] = str(candidate.get("tag") or "")
        tx["target_commit"] = str(candidate.get("commit") or "")
        tx["target_sequence"] = int(candidate.get("releaseSequence") or 0)
        tx["pending_action"] = pending_action
        tx["proxy_url"] = normalized_proxy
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

    def request_cancel(
        self,
        *,
        expected_revision: int,
        operation_id: str,
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """提交取消意图；仅 supervisor 可以结算运行中的事务。"""
        if os.environ.get("XSGENT_UPDATE_CANCEL_PROTOCOL") != _CANCEL_PROTOCOL:
            # Fixed older bootstrap cannot consume an intent. Retain its old
            # locked path; do not report success for an ignored request.
            return self._request_cancel_legacy(
                expected_revision=expected_revision,
                operation_id=operation_id,
                client_ip=client_ip,
            )
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(info.reason or "当前安装模式不支持在线更新", code="unsupported")
        allowed, reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(reason, code="forbidden_remote")
        op_id = operation_id.strip()
        if not op_id or len(op_id.encode("utf-8")) > 256:
            raise UpdateError("operationId 缺失或超长", code="invalid_argument")
        # Linux managed installs only. This lock is never held during
        # downloading, verifying or installing. It gates the irreversible
        # 'switching' journal entry against an acknowledged cancellation.
        import fcntl

        update_dir = self.root / "update"
        info_stat = update_dir.lstat()
        if (
            not stat.S_ISDIR(info_stat.st_mode)
            or info_stat.st_uid != os.getuid()
            or info_stat.st_mode & 0o022
        ):
            raise UpdateError("更新目录权限不可信", code="unsafe_stage")
        fd = os.open(
            update_dir / "cancel.lock",
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            lock_info = os.fstat(fd)
            if (
                not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_uid != os.getuid()
                or lock_info.st_mode & 0o077
                or lock_info.st_nlink != 1
            ):
                raise UpdateError("取消意图锁不可信", code="unsafe_stage")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError("更新切换状态正在结算，请刷新", code="busy") from exc
            tx = self._load_tx()
            if tx.get("operation_id") != op_id or not tx.get("pending_action"):
                raise UpdateError("取消请求与当前事务不匹配", code="revision_conflict")
            if tx.get("state") not in _CANCEL_STATES:
                raise UpdateError("更新已进入不可取消的切换/探活阶段", code="cannot_cancel")
            # Idempotent replay of a previously acknowledged intent.
            if not _cancel_requested(self.root, tx):
                if expected_revision != int(tx.get("state_revision") or 0):
                    raise UpdateError("更新状态已变更，请刷新", code="revision_conflict")
                if not re.fullmatch(r"[0-9a-f]{32}", str(tx.get("cancel_generation", ""))):
                    raise UpdateError("该事务不支持取消意图", code="cannot_cancel")
                _write_cancel_intent(self.root, tx)
        finally:
            os.close(fd)
        # Return current status only; cancellation is not completion.
        return self.status(client_ip=client_ip)

    @_serialize_mutation
    def _request_cancel_legacy(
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

        if not self.verified_lifecycle:
            previous = _safe_pointer_target(self.root, "previous")
            current_receipt = self._current_receipt()
            previous_receipt = _read_json(previous / "install-receipt.json") if previous else None
            if (
                not previous_receipt
                or current_receipt.get("rollback_safe_to") != previous_receipt.get("version")
                or current_receipt.get("rollback_safe_dir", previous.name if previous else "")
                != (previous.name if previous else "")
            ):
                raise UpdateError(
                    "未证明数据回滚兼容，请在本地版本列表另行确认风险", code="incompatible_data"
                )
        op_id = operation_id.strip()
        if not op_id or len(op_id.encode("utf-8")) > 256:
            raise UpdateError("operationId 缺失或超长", code="invalid_argument", exit_code=1)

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
        tx["cancel_generation"] = secrets.token_hex(16)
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

    @_serialize_mutation
    def request_switch(
        self,
        *,
        target_dir: str,
        expected_revision: int,
        operation_id: str,
        allow_incompatible: bool = False,
        client_ip: str = "127.0.0.1",
        trigger_systemd: bool = True,
    ) -> dict[str, Any]:
        """请求监督器切换到本地已安装的指定版本并重启。"""
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持在线切换版本",
                code="unsupported",
                exit_code=1,
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)

        self._require_channels()
        dir_name = str(target_dir or "").strip()
        if not dir_name or not _VERSION_DIR_RE.fullmatch(dir_name) or ".." in dir_name:
            raise UpdateError("非法的目标版本目录名", code="invalid_argument", exit_code=1)

        op_id = operation_id.strip()
        if not op_id or len(op_id.encode("utf-8")) > 256:
            raise UpdateError("operationId 缺失或超长", code="invalid_argument", exit_code=1)

        installed = _list_installed_versions(self.root)
        matched = next((item for item in installed if item["dir"] == dir_name), None)
        if matched is None:
            raise UpdateError("目标版本未安装或不可用", code="version_not_found", exit_code=1)
        if matched["isCurrent"]:
            raise UpdateError("当前已运行该版本，无需切换", code="already_current", exit_code=1)
        if not matched["switchSafe"] and allow_incompatible is not True:
            raise UpdateError(
                "目标版本未声明与当前数据向后兼容，请勾选确认风险后再切换",
                code="incompatible_data",
                exit_code=1,
            )

        tx = self._load_tx()
        if (
            tx.get("operation_id") == op_id
            and tx.get("pending_action") == "switch"
            and tx.get("target_version_dir") == dir_name
        ):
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
        tx["cancel_generation"] = secrets.token_hex(16)
        tx["pending_action"] = "switch"
        tx["from_version_dir"] = Path(info.current_dir).name
        tx["target_version_dir"] = dir_name
        tx["target_version"] = matched["version"]
        tx["target_tag"] = matched["tag"]
        tx["allow_incompatible"] = bool(allow_incompatible)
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

    def dev_branches(
        self,
        *,
        proxy_url: str = "",
        source: str = "github_api",
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """查询官方仓库远端分支列表（支持 GitHub API 与非 API 的 git ls-remote）。"""
        normalized_proxy = normalize_update_proxy_url(proxy_url)
        normalized_source = _normalize_dev_check_source(source)
        can_mutate, _auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if normalized_proxy and not can_mutate:
            raise UpdateError("远端只读客户端不可指定代理", code="forbidden_remote")
        branches = _fetch_dev_branches(proxy_url=normalized_proxy, source=normalized_source)
        default_branch = (
            "master"
            if any(b["name"] == "master" for b in branches)
            else (branches[0]["name"] if branches else "master")
        )
        return {
            "branches": branches,
            "source": normalized_source,
            "defaultBranch": default_branch,
            "checkedAt": _utc_now_iso(),
        }

    @_serialize_mutation
    def dev_check(
        self,
        *,
        branch: str = "master",
        proxy_url: str = "",
        source: str = "github_api",
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """开发版检查：支持 GitHub REST API 或非 API 的 git ls-remote 查询指定分支最新提交。"""
        normalized_proxy = normalize_update_proxy_url(proxy_url)
        normalized_source = _normalize_dev_check_source(source)
        br = normalize_dev_branch(branch)
        info = self.install_info()
        can_mutate, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if normalized_proxy and not can_mutate:
            raise UpdateError("远端只读客户端不可指定代理", code="forbidden_remote")
        if info.install_mode == "managed":
            commit_info = _fetch_latest_master_commit(
                br, proxy_url=normalized_proxy, source=normalized_source
            )
            tx = self._load_tx()
            if (
                self._supports_channels()
                and can_mutate
                and not tx.get("pending_action")
                and tx.get("state") in _IDLE_STATES
            ):
                tx["dev_candidate"] = commit_info
                self._save_tx(tx)
            out = self.status(client_ip=client_ip)
            out["devCandidate"] = commit_info
            return out

        git_info = _inspect_git_dev(
            self._git_repo_root(),
            install_mode=info.install_mode,
            can_mutate_ip=can_mutate,
            auth_reason=auth_reason,
            fetch=True,
            branch=br,
            proxy_url=normalized_proxy,
            source=normalized_source,
        )
        if not git_info["available"]:
            raise UpdateError(
                git_info["blockedReason"] or "当前安装不支持开发版同步",
                code="not_git_repo",
                exit_code=1,
            )
        out = self.status(client_ip=client_ip)
        out["gitDev"] = git_info
        return out

    @_serialize_mutation
    def request_dev_install(
        self,
        *,
        target_sha: str,
        expected_revision: int,
        operation_id: str,
        branch: str = "",
        allow_unverified_dev: bool = False,
        proxy_url: str = "",
        client_ip: str = "127.0.0.1",
        trigger_systemd: bool = True,
    ) -> dict[str, Any]:
        """受管安装版切换到开发版（独立版本目录部署，复用监督器原子切换与失败自动回滚）。"""
        normalized_proxy = normalize_update_proxy_url(proxy_url)
        explicit_branch = normalize_dev_branch(branch) if str(branch or "").strip() else ""
        info = self.install_info()
        if not info.update_supported:
            raise UpdateError(
                info.reason or "当前安装模式不支持受管开发版部署",
                code="unsupported",
                exit_code=1,
            )
        allowed, auth_reason = authorize_update_mutation(client_ip, managed_root=self.root)
        if not allowed:
            raise UpdateError(auth_reason, code="forbidden_remote", exit_code=1)
        self._require_channels()
        if allow_unverified_dev is not True:
            raise UpdateError(
                "开发版未经正式发版签名验证，请先勾选开启开发版渠道后再继续",
                code="dev_opt_in_required",
                exit_code=1,
            )
        sha = str(target_sha or "").strip().lower()
        if not _FULL_SHA_RE.fullmatch(sha):
            raise UpdateError(
                "非法的目标提交 SHA（需 40 位十六进制）", code="invalid_argument", exit_code=1
            )
        op_id = operation_id.strip()
        if not op_id or len(op_id.encode("utf-8")) > 256:
            raise UpdateError("operationId 缺失或超长", code="invalid_argument", exit_code=1)

        tx = self._load_tx()
        if (
            tx.get("operation_id") == op_id
            and tx.get("pending_action") == "install_dev"
            and tx.get("target_sha") == sha
            and (
                not explicit_branch
                or (str(tx.get("target_branch") or "master") == explicit_branch)
            )
        ):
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
        if tx.get("pending_action") or tx.get("state") not in _IDLE_STATES:
            raise UpdateError("已有升级事务", code="busy", exit_code=EXIT_BUSY)

        candidate = tx.get("dev_candidate")
        if explicit_branch:
            target_branch = explicit_branch
        elif isinstance(candidate, dict) and str(candidate.get("branch") or "").strip():
            target_branch = normalize_dev_branch(str(candidate["branch"]))
        else:
            target_branch = "master"

        if (
            not isinstance(candidate, dict)
            or candidate.get("sha") != sha
            or candidate.get("branch") != target_branch
        ):
            raise UpdateError(
                f"提交与已检查的 {target_branch} 快照不匹配", code="candidate_mismatch"
            )
        if target_branch != "master" and not self._supports_dev_branches():
            raise UpdateError(
                f"当前固定 supervisor 仅支持部署 master 分支，暂不支持部署 {target_branch}；"
                "请先按正式签名版本说明刷新 bootstrap",
                code="supervisor_upgrade_required",
            )
        if self._current_receipt().get("commit") == sha:
            raise UpdateError("当前已运行该提交", code="already_current")
        tx["from_version_dir"] = Path(info.current_dir).name
        tx["from_version"] = info.version
        tx["target_channel"] = "dev"
        tx["target_branch"] = target_branch
        tx["target_commit"] = sha
        tx["target_sequence"] = 0
        tx["allow_unverified_dev"] = True
        tx["operation_id"] = op_id
        tx["cancel_generation"] = secrets.token_hex(16)
        tx["pending_action"] = "install_dev"
        tx["proxy_url"] = normalized_proxy
        tx["target_sha"] = sha
        tx["target_tag"] = f"dev-{sha[:7]}"
        tx["target_version"] = f"dev-{sha[:7]}"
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

    @_serialize_mutation
    def request_git_sync(
        self,
        *,
        branch: str = "master",
        run_uv_sync: bool = True,
        allow_unverified_dev: bool = False,
        proxy_url: str = "",
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """源码安装无独立监督器，禁止修改正在执行的源码及虚拟环境。"""
        del branch, run_uv_sync, allow_unverified_dev, proxy_url, client_ip
        raise UpdateError(
            "源码工作树仅支持检查；请停止服务后手动 "
            "git pull --ff-only origin master 与 uv sync --locked，"
            "或迁移到受管安装后使用独立目录源码版一键更新。",
            code="source_requires_supervisor",
        )
