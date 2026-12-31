#!/usr/bin/env python3
"""Linux managed launcher. The supervisor owns the Web child, not the Agent."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# This script is installed in the private, fixed bootstrap directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import updater as upd

REPOSITORY = "MGter/xStreamGent"
REPOSITORY_ID = 1511464444
RELEASE_BASE = f"https://github.com/{REPOSITORY}/releases/download"
VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
PREVIEW_TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+-preview\.[0-9A-Za-z.-]+$")
PROFILES = {
    frozenset(): "requirements-base.txt",
    frozenset(("cpp", "langs")): "requirements-cpp-langs.txt",
    frozenset(("web", "cpp", "langs")): "requirements-web-cpp-langs.txt",
}
DRAIN_TIMEOUT = 180
HEALTH_TIMEOUT = 45


def version_tuple(value: Any) -> tuple[int, ...]:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise upd.UpdaterError("非法正式版本号", code="verify_failed")
    return tuple(int(x) for x in value.split("."))


def get_version_dir(root: Path, pointer: str = "current") -> Path:
    link = root / pointer
    target = link.resolve(strict=True)
    if not link.is_symlink() or target.parent != (root / "versions").resolve():
        raise upd.UpdaterError("版本指针越界", code="invalid_pointer")
    if not (target / ".venv/bin/python").is_file():
        raise upd.UpdaterError("版本解释器缺失", code="invalid_pointer")
    return target


def install_receipt(directory: Path) -> dict[str, Any]:
    receipt = upd.read_json_file(directory / "install-receipt.json")
    if not receipt or receipt.get("install_mode") != "managed":
        raise upd.UpdaterError("安装收据缺失", code="invalid_receipt")
    return receipt


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(root: Path, tx: dict[str, Any], phase: str, **values: Any) -> dict[str, Any]:
    tx = upd.save_transaction(root, {**tx, **values}, new_state=phase)
    _fsync_dir(root / "update")
    return tx


@contextlib.contextmanager
def file_lock(path: Path, flag: int):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, flag)
        yield fd
    finally:
        os.close(fd)


def check_cancel(root: Path, tx: dict[str, Any], stopping=lambda: False) -> None:
    if stopping():
        raise upd.UpdaterError("监督器正在停止，更新未切换", code="interrupted")
    generation = tx.get("cancel_generation")
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        return
    try:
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
                return
            raw = stream.read(4097)
        if len(raw) > 4096:
            return
        intent = json.loads(raw)
    except (OSError, ValueError):
        return
    if isinstance(intent, dict):
        revision = intent.get("requested_revision")
        # tx may be the initial snapshot. Compare against the durable
        # revision to accept requests made during later staging phases.
        current = upd.load_transaction(root)
        if (
            intent.get("schema_version") == 1
            and intent.get("operation_id") == tx.get("operation_id")
            and intent.get("generation") == generation
            and current.get("cancel_generation") == generation
            and current.get("pending_action")
            and type(revision) is int
            and 0 <= revision <= int(current.get("state_revision") or 0)
        ):
            raise upd.UpdaterError("取消升级，当前版本未被替换", code="cancelled")


def _private_directory(path: Path, *, strict: bool = True) -> None:
    info = path.lstat()
    mask = 0o077 if strict else 0o022
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & mask:
        raise upd.UpdaterError("更新临时目录权限或属主不可信", code="unsafe_stage")


def _stage_root(root: Path) -> Path:
    # No historical prefix-based deletion. Only directories in this dedicated
    # private namespace have a known owner and lease protocol.
    _private_directory(root, strict=False)
    _private_directory(root / "update", strict=False)
    directory = root / "update/staging-v1"
    directory.mkdir(mode=0o700, exist_ok=True)
    _private_directory(directory)
    return directory


def _lease_open(path: Path, *, create: bool = False) -> int:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise upd.UpdaterError("更新暂存租约不可信", code="unsafe_stage")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def cancel_gate(root: Path):
    path = root / "update/cancel.lock"
    try:
        fd = _lease_open(path, create=True)
    except FileExistsError:
        fd = _lease_open(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def stage_workspace(root: Path):
    directory = _stage_root(root)
    scratch = directory / ("job-" + secrets.token_hex(16))
    scratch.mkdir(mode=0o700)
    fd = _lease_open(scratch / ".lease", create=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _fsync_dir(scratch)
        _fsync_dir(directory)
        yield scratch, fd
    finally:
        # Close our descriptor and re-acquire a distinct lease. Linux flock
        # is owned by an open file description: a child inheriting our fd
        # can still hold the old lock after the supervisor closes it. If so,
        # preserve all stage files instead of racing the child's writes.
        os.close(fd)
        retire_stage_workspace(scratch)


def retire_stage_workspace(scratch: Path) -> None:
    _private_directory(scratch)
    fd = _lease_open(scratch / ".lease")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise upd.UpdaterError("更新子进程仍持有暂存租约，暂缓清理", code="stage_busy") from exc
        shutil.rmtree(scratch)
        _fsync_dir(scratch.parent)
    finally:
        os.close(fd)


def recover_stage_workspaces(root: Path) -> None:
    """Called under update/lock, before candidate recovery. Never reap a live lease."""
    directory = _stage_root(root)
    for scratch in directory.iterdir():
        if not re.fullmatch(r"job-[0-9a-f]{32}", scratch.name):
            continue
        _private_directory(scratch)
        try:
            # A stage child inherits the lock. A SIGKILL'd supervisor may
            # leave that child running briefly; do not race its writes.
            retire_stage_workspace(scratch)
        except FileNotFoundError:
            # Crash between mkdir and lease creation leaves an empty directory.
            # Do not remove an unrecognized non-empty directory.
            if scratch.is_dir() and not any(scratch.iterdir()):
                scratch.rmdir()
                _fsync_dir(directory)
                continue
            raise upd.UpdaterError("残留暂存目录缺少可信租约", code="unsafe_stage") from None


def run_stage_command(
    argv: list[str],
    *,
    checkpoint,
    lease_fd: int,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    capture_output: bool = False,
    text: bool = False,
    check: bool = True,
    stdin=None,
) -> subprocess.CompletedProcess:
    """Cancellable process-group command, retaining the stage lease until exit."""
    checkpoint()
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=stdin,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
        text=text,
        start_new_session=True,
        pass_fds=(lease_fd,),
    ) as proc:
        deadline = time.monotonic() + timeout
        try:
            while True:
                checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(remaining, 0.25))
                    break
                except subprocess.TimeoutExpired:
                    continue
            checkpoint()
            result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
            if check:
                result.check_returncode()
            return result
        except BaseException:
            # A child may have started other installer processes. Stop the
            # whole process group and reap before deleting its work directory.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=2)
            # The leader may have exited before its grandchildren.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            try:
                proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                # Escaped descendants holding pipes cannot pin our wait.
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                proc.wait()
            raise


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        upd.validate_download_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Proxy-authorization")
            redirected.remove_header("Authorization")
        return redirected


def download_asset(
    url: str, dest: Path, *, size: int, digest: str, proxy_url: str = "", checkpoint=lambda: None
) -> None:
    """Bounded, credential-free fixed-host download. Never execute archive install.sh."""
    upd.validate_download_url(url)
    proxy = _explicit_update_proxy(proxy_url)
    handler = (
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        if proxy
        else urllib.request.ProxyHandler()
    )
    opener = urllib.request.build_opener(handler, ReleaseRedirect())
    deadline = time.monotonic() + 300
    received = 0
    checkpoint()
    with (
        opener.open(
            urllib.request.Request(url, headers={"User-Agent": "xStreamGent-updater"}), timeout=15
        ) as response,
        dest.open("xb") as output,
    ):
        while True:
            checkpoint()
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            received += len(chunk)
            if received > size or time.monotonic() > deadline:
                raise upd.UpdaterError("发布包下载超限", code="download_failed")
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    checkpoint()
    if received != size or upd.sha256_file(dest, checkpoint=checkpoint) != digest:
        raise upd.UpdaterError("发布包大小或 SHA256 不匹配", code="verify_failed")


def verified_candidate(
    root: Path, tx: dict[str, Any], *, channel: str = "stable"
) -> tuple[dict, dict, Path, dict]:
    old = get_version_dir(root)
    installed = install_receipt(old)
    if tx.get("from_version") != installed.get("version") or (
        tx.get("from_version_dir") and tx["from_version_dir"] != old.name
    ):
        raise upd.UpdaterError("当前安装版本已变化，请重新检查", code="revision_conflict")
    if channel == "preview":
        manifest, signature = tx.get("preview_manifest"), tx.get("preview_signature")
    else:
        manifest, signature = tx.get("manifest"), tx.get("signature")
    keys = upd.read_json_file(root / "bootstrap/trusted_keys.json")
    if not isinstance(manifest, dict) or not isinstance(signature, dict) or not keys:
        raise upd.UpdaterError("未找到已确认的签名清单", code="verify_failed")
    if keys.get("repository") != REPOSITORY or keys.get("repository_id") != REPOSITORY_ID:
        raise upd.UpdaterError("本地信任配置与仓库不匹配", code="verify_failed")
    if manifest.get("repository_id") != REPOSITORY_ID:
        raise upd.UpdaterError("发布仓库 ID 不匹配", code="verify_failed")
    if channel == "preview":
        high = upd.read_json_file(root / "update/preview-high-water.json") or {}
        min_seq = max(
            int(installed.get("preview_release_sequence", 0)), int(high.get("sequence", 0))
        )
    else:
        high = upd.read_json_file(root / "update/high-water.json") or {}
        min_seq = max(int(installed.get("release_sequence", 0)), int(high.get("sequence", 0)))
    upd.verify_manifest_offline(
        manifest,
        signature,
        keys,
        expected_repository=REPOSITORY,
        expected_channel=channel,
        min_release_sequence=min_seq,
    )
    version = manifest.get("version")
    if channel == "preview":
        if (
            version_tuple(version) < version_tuple(installed["version"])
            or manifest.get("commit") == installed.get("commit")
            or not str(manifest.get("tag", "")).startswith(f"v{version}-preview.")
            or not isinstance(manifest.get("tag"), str)
            or not PREVIEW_TAG.fullmatch(manifest["tag"])
            or tx.get("target_tag") != manifest.get("tag")
            or tx.get("target_commit") != manifest.get("commit")
            or int(manifest["release_sequence"]) <= min_seq
        ):
            raise upd.UpdaterError("预览版标签、确认快照或发行序号不匹配", code="verify_failed")
    else:
        if (
            (
                version_tuple(version) < version_tuple(installed["version"])
                or (
                    version_tuple(version) == version_tuple(installed["version"])
                    and installed.get("channel", "stable") == "stable"
                )
            )
            or manifest.get("tag") != f"v{version}"
            or tx.get("target_tag") != manifest.get("tag")
            or tx.get("target_commit") != manifest.get("commit")
            or int(manifest["release_sequence"]) <= min_seq
        ):
            raise upd.UpdaterError("版本、确认快照或发行序号不匹配", code="verify_failed")
    compat = manifest.get("data_compatibility")
    if (
        not isinstance(compat, dict)
        or compat.get("downgrade_safe_to") != installed["version"]
        or compat.get("sessions_schema") != 1
        or compat.get("settings_schema") != 1
        or installed.get("channel") == "dev"
        or (
            (channel == "preview" or installed.get("channel") == "preview")
            and (
                not re.fullmatch(r"[0-9a-f]{40}", str(compat.get("downgrade_safe_to_commit") or ""))
                or compat.get("downgrade_safe_to_commit") != installed.get("commit")
            )
        )
    ):
        raise upd.UpdaterError("该发行未声明对当前版本的回滚兼容", code="incompatible_data")
    assets = manifest.get("assets")
    if not isinstance(assets, list):
        raise upd.UpdaterError("发布资产清单无效", code="verify_failed")
    matches = [
        a
        for a in assets
        if isinstance(a, dict)
        and a.get("kind") == "linux-bundle"
        and a.get("supported") is True
        and a.get("name") == f"xsgent-{version}.tar.gz"
    ]
    if len(matches) != 1:
        raise upd.UpdaterError("没有唯一可用的 Linux 包", code="unsupported")
    asset = matches[0]
    size, digest = asset.get("size_bytes"), asset.get("sha256")
    if (
        type(size) is not int
        or not 0 < size <= upd.MAX_BUNDLE_BYTES
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise upd.UpdaterError("资产大小或摘要不合法", code="verify_failed")
    return manifest, asset, old, installed


def _local_install_proxy(value: str) -> str | None:
    """Accept only explicit, credential-free HTTP(S) proxies on numeric loopback.

    Do not resolve hostnames, forward arbitrary URL components or accept a
    remote proxy. An invalid inherited setting is ignored, not logged.
    """
    if (
        not value
        or len(value) > 256
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or any(ch in value for ch in ("@", "?", "#", "%", "\\"))
    ):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or parsed.path not in {"", "/"}:
            return None
        host = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError:
        return None
    if not host.is_loopback or port is None or port == 0:
        return None
    authority = f"[{host}]" if host.version == 6 else str(host)
    return f"{parsed.scheme}://{authority}:{port}"


def _explicit_update_proxy(value: Any) -> str | None:
    """Explicit and inherited updater proxies share the numeric-loopback policy."""
    return _local_install_proxy(value.strip()) if isinstance(value, str) else None


def clean_install_env(root: Path, scratch: Path, *, proxy_url: str = "") -> dict[str, str]:
    # Use the recorded absolute uv executable; don't inherit model/API keys or workspace indexes.
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(scratch),
        "XDG_CACHE_HOME": str(root / "update/cache"),
        "UV_CACHE_DIR": str(root / "update/cache"),
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONNOUSERSITE": "1",
        "XSGENT_HOME": str(scratch / "data"),
        "LANG": "C.UTF-8",
    }
    explicit = _explicit_update_proxy(proxy_url)
    if explicit is not None:
        env["HTTP_PROXY"] = env["http_proxy"] = explicit
        env["HTTPS_PROXY"] = env["https_proxy"] = explicit
    else:
        # Respect lowercase proxy precedence, but mirror only the one validated
        # value to both spellings. No ALL_PROXY, NO_PROXY, credentials or TLS overrides.
        for name in ("HTTP_PROXY", "HTTPS_PROXY"):
            proxy = _local_install_proxy(os.environ.get(name.lower(), os.environ.get(name, "")))
            if proxy is not None:
                env[name] = env[name.lower()] = proxy
    if "HTTP_PROXY" in env or "HTTPS_PROXY" in env:
        # Local enterprise proxies can use a CA installed in the host system
        # store. Explicitly use that trust store, never an inherited CA path
        # or an insecure-TLS switch. The second name supports older uv.
        env["UV_SYSTEM_CERTS"] = env["UV_NATIVE_TLS"] = "true"
    return env


def stage(
    root: Path,
    tx: dict[str, Any],
    *,
    fetch=download_asset,
    channel: str = "stable",
    checkpoint=lambda: None,
) -> tuple[dict, Path]:
    checkpoint()
    manifest, asset, old, receipt = verified_candidate(root, tx, channel=channel)
    profile = PROFILES.get(frozenset(receipt.get("extras", [])))
    uv = receipt.get("uv_path")
    if (
        not profile
        or not isinstance(uv, str)
        or not Path(uv).is_absolute()
        or not Path(uv).is_file()
    ):
        raise upd.UpdaterError("安装 profile 或可信 uv 不可用，请手动迁移", code="unsupported")
    if shutil.disk_usage(root).free < 3 * 1024**3:
        raise upd.UpdaterError("升级需要至少 3 GiB 空余磁盘", code="disk_full")
    version = manifest["version"]
    name = (
        f"preview-{version}-{asset['sha256'][:12]}"
        if channel == "preview"
        else f"{version}-{asset['sha256'][:12]}"
    )
    target = root / "versions" / name
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.resolve().parent != (root / "versions").resolve():
            raise upd.UpdaterError("候选目录越界", code="candidate_exists")
        cached = install_receipt(target)
        if (
            cached.get("version") == version
            and cached.get("bundle_sha256") == asset["sha256"]
            and cached.get("commit") == manifest["commit"]
            and cached.get("channel") == channel
            and cached.get(
                "preview_release_sequence" if channel == "preview" else "release_sequence"
            )
            == manifest["release_sequence"]
            and cached.get("rollback_safe_dir") == old.name
            and (target / ".venv/bin/python").is_file()
        ):
            return save(root, tx, "staged", staged_version_dir=name), target
        raise upd.UpdaterError("候选版本目录已存在且不能确认完整", code="candidate_exists")
    with stage_workspace(root) as (scratch, lease_fd):
        archive = scratch / "bundle.tar.gz"
        tx_proxy = _explicit_update_proxy(tx.get("proxy_url")) or ""
        tx = save(root, tx, "downloading")
        checkpoint()
        if fetch is download_asset:
            fetch(
                f"{RELEASE_BASE}/{manifest['tag']}/{asset['name']}",
                archive,
                size=asset["size_bytes"],
                digest=asset["sha256"],
                proxy_url=tx_proxy,
                checkpoint=checkpoint,
            )
        else:
            fetch(
                f"{RELEASE_BASE}/{manifest['tag']}/{asset['name']}",
                archive,
                size=asset["size_bytes"],
                digest=asset["sha256"],
            )
        checkpoint()
        # Test transports also have to pass the exact same digest/size check.
        if (
            archive.stat().st_size != asset["size_bytes"]
            or upd.sha256_file(archive, checkpoint=checkpoint) != asset["sha256"]
        ):
            raise upd.UpdaterError("发布包摘要不匹配", code="verify_failed")
        tx = save(root, tx, "verifying")
        unpacked = upd.safe_extract_bundle(archive, scratch / "unpack", checkpoint=checkpoint)
        wheels = list(unpacked.glob(f"xsgent-{version}-*.whl"))
        req = unpacked / profile
        if len(wheels) != 1 or not req.is_file():
            raise upd.UpdaterError("发布包缺少 wheel 或 profile", code="verify_failed")
        checkpoint()
        tx = save(root, tx, "preparing", staged_version_dir=name)
        target.mkdir(mode=0o700)
        env = clean_install_env(root, scratch, proxy_url=tx_proxy)
        python = target / ".venv/bin/python"

        def run(argv: list[str]) -> None:
            run_stage_command(
                argv,
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=scratch,
                env=env,
                check=True,
                timeout=240,
                stdin=subprocess.DEVNULL,
            )

        try:
            # Reuse the known interpreter rather than downloading another runtime.
            run([uv, "venv", "--python", str(old / ".venv/bin/python"), str(target / ".venv")])
            run(
                [
                    uv,
                    "pip",
                    "install",
                    "--python",
                    str(python),
                    "--require-hashes",
                    "--only-binary=:all:",
                    "-r",
                    str(req),
                ]
            )
            run([uv, "pip", "install", "--python", str(python), "--no-deps", str(wheels[0])])
            run([uv, "pip", "check", "--python", str(python)])
            result = run_stage_command(
                [str(python), "-I", "-c", "import xsgent; print(xsgent.__version__)"],
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=scratch,
                env=env,
                check=True,
                timeout=30,
                capture_output=True,
                text=True,
            )
            if result.stdout.strip() != version:
                raise upd.UpdaterError("候选解释器版本不匹配", code="verify_failed")
            run([str(python), "-I", "-m", "xsgent", "--help"])
            cli_proto = _detect_cli_update_protocol(
                python, checkpoint=checkpoint, lease_fd=lease_fd, cwd=scratch, env=env
            )
            checkpoint()
            upd.atomic_write_json(
                target / "install-receipt.json",
                {
                    **receipt,
                    "cli_update_protocol": cli_proto,
                    "channel": channel,
                    "tag": manifest["tag"],
                    "version": version,
                    "version_dir": name,
                    "commit": manifest["commit"],
                    "wheel_sha256": upd.sha256_file(wheels[0]),
                    "bundle_sha256": asset["sha256"],
                    "release_sequence": (
                        int(receipt.get("release_sequence", 0))
                        if channel == "preview"
                        else manifest["release_sequence"]
                    ),
                    **(
                        {"preview_release_sequence": manifest["release_sequence"]}
                        if channel == "preview"
                        else {}
                    ),
                    "rollback_safe_to": receipt["version"],
                    "rollback_safe_dir": old.name,
                    "installed_at": upd._utc_now_iso(),
                },
            )
            _fsync_dir(target)
        except BaseException:
            # Unique candidate only, never the old installation.
            shutil.rmtree(target, ignore_errors=True)
            raise
    return save(root, tx, "staged", staged_version_dir=name), target


_DEV_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _normalize_dev_branch(value: Any) -> str:
    raw = str(value or "").strip()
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
        raise upd.UpdaterError("开发版分支名非法", code="candidate_mismatch")
    for seg in raw.split("/"):
        if not seg or seg.startswith(".") or seg.endswith(".lock"):
            raise upd.UpdaterError("开发版分支名非法", code="candidate_mismatch")
    return raw


def stage_dev_commit(
    root: Path, tx: dict[str, Any], *, checkpoint=lambda: None
) -> tuple[dict, Path]:
    """在独立版本目录部署指定分支 commit（绝不修改当前运行目录，复用原子切换与回滚）。"""
    checkpoint()
    sha = str(tx.get("target_sha") or "").strip().lower()
    candidate = tx.get("dev_candidate")
    raw_branch = tx.get("target_branch") or (
        candidate.get("branch") if isinstance(candidate, dict) else "master"
    )
    branch = _normalize_dev_branch(raw_branch)
    if (
        not re.fullmatch(r"[0-9a-f]{40}", sha)
        or tx.get("allow_unverified_dev") is not True
        or not isinstance(candidate, dict)
        or candidate.get("branch") != branch
        or candidate.get("sha") != sha
        or tx.get("target_commit") != sha
    ):
        raise upd.UpdaterError(
            f"开发版必须绑定已确认的 {branch} SHA", code="candidate_mismatch"
        )
    old = get_version_dir(root)
    receipt = install_receipt(old)
    if tx.get("from_version_dir") != old.name or tx.get("from_version") != receipt["version"]:
        raise upd.UpdaterError("当前安装已变化", code="revision_conflict")
    uv = receipt.get("uv_path")
    extras = frozenset(receipt.get("extras") or [])
    if (
        not isinstance(uv, str)
        or not Path(uv).is_absolute()
        or not Path(uv).is_file()
        or extras not in PROFILES
        or shutil.which("git") is None
    ):
        raise upd.UpdaterError("缺少受信 uv、git 或安装 profile", code="unsupported")
    if shutil.disk_usage(root).free < 3 * 1024**3:
        raise upd.UpdaterError("升级需要至少 3 GiB 空余磁盘", code="disk_full")
    name = f"dev-{sha[:12]}-{secrets.token_hex(4)}"
    target = root / "versions" / name
    tx = save(root, tx, "preparing", staged_version_dir=name)
    with stage_workspace(root) as (scratch, lease_fd):
        target.mkdir(mode=0o700)
        tx_proxy = _explicit_update_proxy(tx.get("proxy_url")) or ""
        env = clean_install_env(root, scratch, proxy_url=tx_proxy)
        env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "UV_PROJECT_ENVIRONMENT": str(target / ".venv"),
            }
        )
        source = scratch / "source"
        python = target / ".venv/bin/python"
        try:
            git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
            run_stage_command(
                [
                    *git,
                    "clone",
                    "--depth",
                    "1",
                    "--single-branch",
                    "--branch",
                    branch,
                    "--",
                    f"https://github.com/{REPOSITORY}.git",
                    str(source),
                ],
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=scratch,
                env=env,
                check=True,
                timeout=180,
                stdin=subprocess.DEVNULL,
            )
            fetched = run_stage_command(
                [*git, "rev-parse", "HEAD"],
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=source,
                env=env,
                check=True,
                timeout=15,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if fetched != sha:
                raise upd.UpdaterError(
                    f"{branch} 已更新，请重新检查并确认", code="candidate_mismatch"
                )
            import tomllib

            project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8")).get(
                "project"
            )
            version = project.get("version") if isinstance(project, dict) else None
            if version_tuple(version) < version_tuple(receipt["version"]):
                raise upd.UpdaterError("源码版本低于当前安装版本", code="downgrade_blocked")
            args = [
                uv,
                "sync",
                "--locked",
                "--no-dev",
                "--no-editable",
                "--python",
                str(old / ".venv/bin/python"),
            ]
            for extra in sorted(extras):
                args.extend(["--extra", extra])
            run_stage_command(
                args,
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=source,
                env=env,
                check=True,
                timeout=360,
                stdin=subprocess.DEVNULL,
            )
            result = run_stage_command(
                [str(python), "-I", "-c", "import xsgent; print(xsgent.__version__)"],
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=scratch,
                env=env,
                check=True,
                timeout=30,
                capture_output=True,
                text=True,
            )
            if result.stdout.strip() != version:
                raise upd.UpdaterError("候选解释器版本不匹配", code="verify_failed")
            run_stage_command(
                [str(python), "-I", "-m", "xsgent", "--help"],
                checkpoint=checkpoint,
                lease_fd=lease_fd,
                cwd=scratch,
                env=env,
                check=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
            )
            # Source has no signed compatibility declaration. Startup health rollback is
            # safe before writes are enabled; later data rollback requires explicit consent.
            cli_proto = _detect_cli_update_protocol(
                python, checkpoint=checkpoint, lease_fd=lease_fd, cwd=scratch, env=env
            )
            checkpoint()
            upd.atomic_write_json(
                target / "install-receipt.json",
                {
                    **receipt,
                    "cli_update_protocol": cli_proto,
                    "channel": "dev",
                    "branch": branch,
                    "version": version,
                    "tag": f"dev-{sha[:12]}",
                    "version_dir": name,
                    "commit": sha,
                    "rollback_safe_to": "",
                    "rollback_safe_dir": "",
                    "bundle_sha256": "",
                    "wheel_sha256": "",
                    "installed_at": upd._utc_now_iso(),
                },
            )
            _fsync_dir(target)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
    return save(root, tx, "staged", staged_version_dir=name), target



def _detect_cli_update_protocol(
    python: Path,
    *,
    checkpoint,
    lease_fd: int,
    cwd: Path,
    env: dict[str, str],
) -> str:
    try:
        res = run_stage_command(
            [
                str(python),
                "-I",
                "-c",
                "from xsgent.app.update_lifecycle import CLI_UPDATE_PROTOCOL; "
                "print(CLI_UPDATE_PROTOCOL)",
            ],
            checkpoint=checkpoint,
            lease_fd=lease_fd,
            cwd=cwd,
            env=env,
            check=False,
            timeout=15,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode == 0 and res.stdout.strip() == "rpc-v1":
        return "rpc-v1"
    return ""


def _is_lockless_update_cli(version_dir: Path, args: list[str]) -> bool:
    if not args or args[0] != "update":
        return False
    try:
        raw = install_receipt(version_dir)
    except upd.UpdaterError:
        return False
    return raw.get("cli_update_protocol") == "rpc-v1"


class Supervisor:
    def __init__(self, root: Path, argv: list[str], *, fetch=download_asset) -> None:
        self.root, self.argv = root, argv
        self.fetch = fetch
        self.child: subprocess.Popen | None = None
        self.nonce = ""
        self.stopping = False
        self.bound_port = 0
        self.writer_fd: int | None = None

    def acquire_writer(self, exclusive=False):
        if self.writer_fd is None:
            self.writer_fd = os.open(
                self.root / "update/writer.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600
            )
        try:
            fcntl.flock(
                self.writer_fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
            )
            return True
        except BlockingIOError:
            return False

    def release_writer(self):
        if self.writer_fd is not None:
            os.close(self.writer_fd)
            self.writer_fd = None

    def start(self, *, first=False):
        current = get_version_dir(self.root)
        self.nonce = secrets.token_hex(16)
        environment = {
            **os.environ,
            "XSGENT_MANAGED_ROOT": str(self.root),
            "XSGENT_UPDATE_SUPERVISOR": self.nonce,
            "XSGENT_UPDATE_FEATURES": "channels-v2",
            "XSGENT_UPDATE_CANCEL_PROTOCOL": "intent-v1",
            "XSGENT_UPDATE_DEV_BRANCHES": "branch-v1",
        }
        if not first:
            environment["XSGENT_WEB_NO_OPEN"] = "1"
            if self.bound_port:
                environment["XSGENT_WEB_RESTART_PORT"] = str(self.bound_port)
        self.child = subprocess.Popen(
            [str(current / ".venv/bin/python"), "-I", "-m", "xsgent", *self.argv], env=environment
        )

    def marker(self, kind):
        return upd.read_json_file(self.root / "update" / f"{kind}-{self.nonce}.json") or {}

    def healthy(self, version):
        deadline = time.monotonic() + HEALTH_TIMEOUT
        consecutive = 0
        # The switch has already committed to its journal. A stop signal
        # must not turn a viable old-version rollback into recovery_required
        # merely by bypassing the health check.
        while time.monotonic() < deadline:
            if not self.child or self.child.poll() is not None:
                return False
            marker = self.marker("ready")
            if (
                marker.get("version") == version
                and marker.get("pid") == self.child.pid
                and marker.get("prefix") == str((get_version_dir(self.root) / ".venv").resolve())
            ):
                consecutive += 1
                if consecutive >= 3:
                    return True
            else:
                consecutive = 0
            time.sleep(1)
        return False

    def terminate(self):
        if self.child and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=10)

    def drain(self, tx):
        self.bound_port = int(self.marker("ready").get("port") or 0)
        upd.write_maintenance(self.root, operation_id=tx["operation_id"], reason="draining")
        deadline = time.monotonic() + DRAIN_TIMEOUT
        while time.monotonic() < deadline and not self.stopping:
            check_cancel(self.root, tx, lambda: self.stopping)
            if self.child and self.child.poll() is not None:
                ack = self.marker("drained")
                return (
                    ack.get("operation_id") == tx["operation_id"]
                    and ack.get("pid") == self.child.pid
                )
            time.sleep(0.25)
        return False

    def _has_drained_ack(self, tx):
        marker = self.marker("drained")
        return bool(
            self.child
            and marker.get("pid") == self.child.pid
            and marker.get("operation_id") == tx.get("operation_id")
        )

    def _resume_old_after_drain(self, tx):
        # If the old Web already acknowledged the drain it may be just
        # about to exit. Settle its shutdown and restart the same old
        # version, rather than letting a cancelled drain kill the service.
        if self.child and (self.child.poll() is not None or self._has_drained_ack(tx)):
            self.terminate()
            if not self.stopping:
                self.start()

    def switch(self, tx, target):
        check_cancel(self.root, tx, lambda: self.stopping)
        old = get_version_dir(self.root)
        old_receipt = install_receipt(old)
        tx = save(
            self.root,
            tx,
            "waiting_idle",
            old_target=f"versions/{old.name}",
            new_target=f"versions/{target.name}",
        )
        try:
            drained = self.drain(tx)
        except upd.UpdaterError:
            upd.clear_maintenance(self.root)
            self._resume_old_after_drain(tx)
            raise
        if not drained:
            upd.clear_maintenance(self.root)
            self._resume_old_after_drain(tx)
            check_cancel(self.root, tx, lambda: self.stopping)
            return save(
                self.root,
                tx,
                "staged",
                pending_action="",
                last_error={"code": "writer_busy", "message": "任务或终端尚未排空，请稍后重试"},
            )
        self.release_writer()
        if not self.acquire_writer(exclusive=True):
            upd.clear_maintenance(self.root)
            self.release_writer()
            self.acquire_writer()
            if not self.stopping:
                self.start()
            check_cancel(self.root, tx, lambda: self.stopping)
            return save(
                self.root,
                tx,
                "staged",
                pending_action="",
                last_error={"code": "writer_busy", "message": "仍有其他运行中的 xsgent 进程"},
            )
        prior_previous = (
            os.readlink(self.root / "previous") if (self.root / "previous").is_symlink() else None
        )
        try:
            # Linearize the final cancellable decision against the RPC's
            # short cancel.lock. No caller can acknowledge cancellation after
            # the durable switching journal entry, even if the pointer hasn't
            # changed yet.
            with cancel_gate(self.root):
                check_cancel(self.root, tx, lambda: self.stopping)
                tx = save(self.root, tx, "switching", prior_previous=prior_previous)
        except (OSError, upd.UpdaterError):
            upd.clear_maintenance(self.root)
            self.release_writer()
            self.acquire_writer()
            if not self.stopping:
                self.start()
            raise
        try:
            upd.atomic_symlink_replace(self.root / "previous", f"versions/{old.name}")
            upd.atomic_symlink_replace(self.root / "current", f"versions/{target.name}")
            _fsync_dir(self.root)
            upd.write_maintenance(self.root, operation_id=tx["operation_id"], reason="health_check")
            tx = save(self.root, tx, "starting")
            self.start()
            tx = save(self.root, tx, "health_check")
            if not self.healthy(install_receipt(target)["version"]):
                raise upd.UpdaterError("新版健康检查未通过", code="health_failed")
            if tx.get("pending_action") == "install":
                upd.atomic_write_json(
                    self.root / "update/high-water.json",
                    {"sequence": int(install_receipt(target)["release_sequence"])},
                )
            elif tx.get("pending_action") == "install_preview":
                upd.atomic_write_json(
                    self.root / "update/preview-high-water.json",
                    {"sequence": int(install_receipt(target).get("preview_release_sequence") or 0)},
                )
            tx = save(
                self.root,
                tx,
                "rolled_back" if tx.get("pending_action") == "rollback" else "committed",
                pending_action="",
                candidate=None,
                preview_candidate=None,
                dev_candidate=None,
                last_error=None,
            )
            self.release_writer()
            self.acquire_writer()
            upd.clear_maintenance(self.root)
            return tx
        except (OSError, ValueError, upd.UpdaterError, subprocess.SubprocessError):
            self.terminate()
            upd.atomic_symlink_replace(self.root / "current", f"versions/{old.name}")
            if prior_previous:
                upd.atomic_symlink_replace(self.root / "previous", prior_previous)
            else:
                (self.root / "previous").unlink(missing_ok=True)
            _fsync_dir(self.root)
            self.start()
            if self.healthy(old_receipt["version"]):
                tx = save(
                    self.root,
                    tx,
                    "rolled_back",
                    pending_action="",
                    last_error={"code": "health_failed", "message": "新版启动失败，已恢复原版本"},
                )
                self.release_writer()
                self.acquire_writer()
                upd.clear_maintenance(self.root)
            else:
                self.terminate()
                tx = save(
                    self.root,
                    tx,
                    "recovery_required",
                    pending_action="",
                    last_error={
                        "code": "recovery_required",
                        "message": "旧版也无法启动，请人工恢复",
                    },
                )
            return tx

    def recover(self):
        recover_stage_workspaces(self.root)
        raw = self.root / "update/transaction.json"
        existing = upd.read_json_file(raw)
        if raw.exists() and (not existing or existing.get("state") not in upd.VALID_STATES):
            raise upd.UpdaterError("事务日志损坏，拒绝启动")
        tx = upd.load_transaction(self.root)
        if tx.get("state") in ("switching", "starting", "health_check", "rollback"):
            old = tx.get("old_target")
            if not isinstance(old, str) or not re.fullmatch(r"versions/[0-9A-Za-z.-]+", old):
                raise upd.UpdaterError("恢复事务缺少可信旧版本指针")
            directory = self.root / old
            install_receipt(directory)
            upd.atomic_symlink_replace(self.root / "current", old)
            prior = tx.get("prior_previous")
            if isinstance(prior, str) and re.fullmatch(r"versions/[0-9A-Za-z.-]+", prior):
                prior_dir = self.root / prior
                if not prior_dir.is_symlink() and prior_dir.is_dir():
                    install_receipt(prior_dir)
                    upd.atomic_symlink_replace(self.root / "previous", prior)
                else:
                    (self.root / "previous").unlink(missing_ok=True)
            else:
                (self.root / "previous").unlink(missing_ok=True)
            _fsync_dir(self.root)
            save(
                self.root,
                tx,
                "rolled_back",
                pending_action="",
                last_error={"code": "interrupted", "message": "升级中断，已还原原版本"},
            )
        elif tx.get("pending_action"):
            staged = tx.get("staged_version_dir")
            if (
                tx.get("state") == "preparing"
                and isinstance(staged, str)
                and re.fullmatch(r"[0-9A-Za-z.-]+", staged)
            ):
                target = self.root / "versions" / staged
                if (
                    target.is_dir()
                    and not target.is_symlink()
                    and target.resolve().parent == (self.root / "versions").resolve()
                    and target != get_version_dir(self.root)
                    and not (target / "install-receipt.json").exists()
                ):
                    shutil.rmtree(target)
            save(
                self.root,
                tx,
                "idle",
                pending_action="",
                last_error={"code": "interrupted", "message": "上次更新中断，请重新检查"},
            )
        elif tx.get("state") == "recovery_required":
            raise upd.UpdaterError("存在需人工恢复的事务，拒绝自动启动")
        upd.clear_maintenance(self.root)

    def run(self):
        with file_lock(self.root / "update/web.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
            with upd.exclusive_updater_lock(self.root):
                self.recover()
            if not self.acquire_writer():
                raise upd.UpdaterError("更新维护中，无法启动")
            self.start(first=True)
            try:
                while self.child and not self.stopping:
                    tx = upd.load_transaction(self.root)
                    if self.child.poll() is not None:
                        error = tx.get("last_error") or {}
                        if (
                            not tx.get("pending_action")
                            and error.get("code") in ("cancelled", "writer_busy")
                            and self._has_drained_ack(tx)
                        ):
                            # The old Web may acknowledge after maintenance
                            # clears. Restart only the matching drained child.
                            self.start()
                            continue
                        break
                    if tx.get("pending_action") in (
                        "install",
                        "install_preview",
                        "install_dev",
                        "rollback",
                        "switch",
                    ):
                        try:
                            with upd.exclusive_updater_lock(self.root):
                                tx = upd.load_transaction(self.root)
                                action = tx.get("pending_action")

                                def checkpoint(tx=tx):
                                    check_cancel(self.root, tx, lambda: self.stopping)

                                checkpoint()
                                if action == "install":
                                    tx, target = stage(
                                        self.root,
                                        tx,
                                        fetch=self.fetch,
                                        channel="stable",
                                        checkpoint=checkpoint,
                                    )
                                elif action == "install_preview":
                                    tx, target = stage(
                                        self.root,
                                        tx,
                                        fetch=self.fetch,
                                        channel="preview",
                                        checkpoint=checkpoint,
                                    )
                                elif action == "install_dev":
                                    tx, target = stage_dev_commit(
                                        self.root, tx, checkpoint=checkpoint
                                    )
                                elif action == "rollback":
                                    target = get_version_dir(self.root, "previous")
                                    current = install_receipt(get_version_dir(self.root))
                                    if (
                                        current.get("rollback_safe_to")
                                        != install_receipt(target)["version"]
                                        or current.get("rollback_safe_dir", target.name)
                                        != target.name
                                    ):
                                        raise upd.UpdaterError(
                                            "未证明数据向后兼容", code="incompatible_data"
                                        )
                                elif action == "switch":
                                    target_name = str(tx.get("target_version_dir") or "").strip()
                                    if (
                                        not re.fullmatch(r"[0-9A-Za-z._-]+", target_name)
                                        or ".." in target_name
                                    ):
                                        raise upd.UpdaterError(
                                            "非法目标版本目录", code="invalid_argument"
                                        )
                                    target = self.root / "versions" / target_name
                                    if (
                                        target.is_symlink()
                                        or not target.is_dir()
                                        or target.resolve().parent
                                        != (self.root / "versions").resolve()
                                    ):
                                        raise upd.UpdaterError(
                                            "目标版本目录不可用", code="version_not_found"
                                        )
                                    current_dir = get_version_dir(self.root)
                                    if tx.get("from_version_dir") != current_dir.name:
                                        raise upd.UpdaterError(
                                            "当前安装已变化", code="revision_conflict"
                                        )
                                    current = install_receipt(current_dir)
                                    target_receipt = install_receipt(target)
                                    previous = self.root / "previous"
                                    safe = (
                                        current.get("channel", "stable") != "dev"
                                        and target_receipt.get("channel", "stable") != "dev"
                                        and (
                                            (
                                                previous.is_symlink()
                                                and previous.resolve() == target
                                                and current.get("rollback_safe_to")
                                                == target_receipt["version"]
                                                and current.get("rollback_safe_dir", target.name)
                                                == target.name
                                            )
                                            or (
                                                current.get("channel", "stable")
                                                == target_receipt.get("channel", "stable")
                                                == "stable"
                                                and target_receipt.get("rollback_safe_to")
                                                == current["version"]
                                                and version_tuple(target_receipt["version"])
                                                > version_tuple(current["version"])
                                            )
                                        )
                                    )
                                    if tx.get("allow_incompatible") is not True and not safe:
                                        raise upd.UpdaterError(
                                            "未证明数据向后兼容", code="incompatible_data"
                                        )
                                else:
                                    continue
                                checkpoint()
                                self.switch(tx, target)
                        except (
                            OSError,
                            ValueError,
                            upd.UpdaterError,
                            subprocess.SubprocessError,
                        ) as exc:
                            upd.clear_maintenance(self.root)
                            tx = upd.load_transaction(self.root)
                            save(
                                self.root,
                                tx,
                                "idle",
                                pending_action="",
                                last_error={
                                    "code": getattr(exc, "code", "update_failed"),
                                    "message": (
                                        str(exc)
                                        if getattr(exc, "code", "") in ("cancelled", "interrupted")
                                        else "升级准备失败，当前版本未被替换"
                                    ),
                                },
                            )
                    time.sleep(0.4)
                if self.child:
                    return self.child.poll() or 0
                return 1
            finally:
                self.terminate()
                self.release_writer()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("args", nargs=argparse.REMAINDER)
    ns = parser.parse_args()
    root = ns.root.resolve()
    args = ns.args[1:] if ns.args[:1] == ["--"] else ns.args
    if not args or args[0] != "web":
        # Only the narrowly scoped update client may snapshot the version before
        # the writer lock. Ordinary commands resolve current *under* the lease.
        version_dir = get_version_dir(root) if args[:1] == ["update"] else None
        if version_dir is not None and _is_lockless_update_cli(version_dir, args):
            env = dict(os.environ)
            env["XSGENT_UPDATE_CLI_PROTOCOL"] = "rpc-v1"
            return subprocess.call(
                [str(version_dir / ".venv/bin/python"), "-I", "-m", "xsgent", *args],
                env=env,
            )
        with file_lock(root / "update/writer.lock", fcntl.LOCK_SH | fcntl.LOCK_NB):
            if (root / "update/maintenance.json").exists():
                raise SystemExit("更新维护中，请稍后再试")
            return subprocess.call(
                [str(get_version_dir(root) / ".venv/bin/python"), "-I", "-m", "xsgent", *args]
            )
    supervisor = Supervisor(root, args)

    def stop(*_):
        supervisor.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return supervisor.run()


if __name__ == "__main__":
    raise SystemExit(main())
