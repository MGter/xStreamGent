#!/usr/bin/env python3
"""Linux managed launcher. The supervisor owns the Web child, not the Agent."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import ipaddress
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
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


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        upd.validate_download_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Proxy-authorization")
            redirected.remove_header("Authorization")
        return redirected


def download_asset(url: str, dest: Path, *, size: int, digest: str) -> None:
    """Bounded, credential-free fixed-host download. Never execute archive install.sh."""
    upd.validate_download_url(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(), ReleaseRedirect())
    deadline = time.monotonic() + 300
    received = 0
    with (
        opener.open(
            urllib.request.Request(url, headers={"User-Agent": "xStreamGent-updater"}), timeout=15
        ) as response,
        dest.open("xb") as output,
    ):
        while chunk := response.read(1024 * 256):
            received += len(chunk)
            if received > size or time.monotonic() > deadline:
                raise upd.UpdaterError("发布包下载超限", code="download_failed")
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    if received != size or upd.sha256_file(dest) != digest:
        raise upd.UpdaterError("发布包大小或 SHA256 不匹配", code="verify_failed")


def verified_candidate(root: Path, tx: dict[str, Any]) -> tuple[dict, dict, Path, dict]:
    old = get_version_dir(root)
    installed = install_receipt(old)
    if tx.get("from_version") != installed.get("version"):
        raise upd.UpdaterError("当前安装版本已变化，请重新检查", code="revision_conflict")
    manifest, signature = tx.get("manifest"), tx.get("signature")
    keys = upd.read_json_file(root / "bootstrap/trusted_keys.json")
    if not isinstance(manifest, dict) or not isinstance(signature, dict) or not keys:
        raise upd.UpdaterError("未找到已确认的签名清单", code="verify_failed")
    if keys.get("repository") != REPOSITORY or keys.get("repository_id") != REPOSITORY_ID:
        raise upd.UpdaterError("本地信任配置与仓库不匹配", code="verify_failed")
    if manifest.get("repository_id") != REPOSITORY_ID:
        raise upd.UpdaterError("发布仓库 ID 不匹配", code="verify_failed")
    high = upd.read_json_file(root / "update/high-water.json") or {}
    min_seq = max(int(installed.get("release_sequence", 0)), int(high.get("sequence", 0)))
    upd.verify_manifest_offline(
        manifest,
        signature,
        keys,
        expected_repository=REPOSITORY,
        expected_channel="stable",
        min_release_sequence=min_seq,
    )
    version = manifest.get("version")
    if (
        version_tuple(version) <= version_tuple(installed["version"])
        or manifest.get("tag") != f"v{version}"
        or tx.get("target_tag") != manifest.get("tag")
        or tx.get("target_commit") != manifest.get("commit")
        or int(manifest["release_sequence"]) <= min_seq
    ):
        raise upd.UpdaterError("版本、确认快照或发行序号不匹配", code="verify_failed")
    compat = manifest.get("data_compatibility")
    if not isinstance(compat, dict) or compat.get("downgrade_safe_to") != installed["version"]:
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


def clean_install_env(root: Path, scratch: Path) -> dict[str, str]:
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


def stage(root: Path, tx: dict[str, Any], *, fetch=download_asset) -> tuple[dict, Path]:
    manifest, asset, old, receipt = verified_candidate(root, tx)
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
    name = f"{version}-{asset['sha256'][:12]}"
    target = root / "versions" / name
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.resolve().parent != (root / "versions").resolve():
            raise upd.UpdaterError("候选目录越界", code="candidate_exists")
        cached = install_receipt(target)
        if (
            cached.get("version") == version
            and cached.get("bundle_sha256") == asset["sha256"]
            and cached.get("commit") == manifest["commit"]
            and cached.get("release_sequence") == manifest["release_sequence"]
            and (target / ".venv/bin/python").is_file()
        ):
            return save(root, tx, "staged", staged_version_dir=name), target
        raise upd.UpdaterError("候选版本目录已存在且不能确认完整", code="candidate_exists")
    with tempfile.TemporaryDirectory(dir=root / "update", prefix="stage-") as tmp:
        scratch = Path(tmp)
        archive = scratch / "bundle.tar.gz"
        tx = save(root, tx, "downloading")
        fetch(
            f"{RELEASE_BASE}/{manifest['tag']}/{asset['name']}",
            archive,
            size=asset["size_bytes"],
            digest=asset["sha256"],
        )
        # Test transports also have to pass the exact same digest/size check.
        if (
            archive.stat().st_size != asset["size_bytes"]
            or upd.sha256_file(archive) != asset["sha256"]
        ):
            raise upd.UpdaterError("发布包摘要不匹配", code="verify_failed")
        tx = save(root, tx, "verifying")
        unpacked = upd.safe_extract_bundle(archive, scratch / "unpack")
        wheels = list(unpacked.glob(f"xsgent-{version}-*.whl"))
        req = unpacked / profile
        if len(wheels) != 1 or not req.is_file():
            raise upd.UpdaterError("发布包缺少 wheel 或 profile", code="verify_failed")
        tx = save(root, tx, "preparing", staged_version_dir=name)
        target.mkdir(mode=0o700)
        env = clean_install_env(root, scratch)
        python = target / ".venv/bin/python"

        def run(argv: list[str]) -> None:
            subprocess.run(
                argv, cwd=scratch, env=env, check=True, timeout=240, stdin=subprocess.DEVNULL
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
            result = subprocess.run(
                [str(python), "-I", "-c", "import xsgent; print(xsgent.__version__)"],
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
            upd.atomic_write_json(
                target / "install-receipt.json",
                {
                    **receipt,
                    "version": version,
                    "version_dir": name,
                    "commit": manifest["commit"],
                    "wheel_sha256": upd.sha256_file(wheels[0]),
                    "bundle_sha256": asset["sha256"],
                    "release_sequence": manifest["release_sequence"],
                    "rollback_safe_to": receipt["version"],
                    "installed_at": upd._utc_now_iso(),
                },
            )
            _fsync_dir(target)
        except BaseException:
            # Unique candidate only, never the old installation.
            shutil.rmtree(target, ignore_errors=True)
            raise
    return save(root, tx, "staged", staged_version_dir=name), target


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
        while time.monotonic() < deadline and not self.stopping:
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
            if self.child and self.child.poll() is not None:
                ack = self.marker("drained")
                return (
                    ack.get("operation_id") == tx["operation_id"]
                    and ack.get("pid") == self.child.pid
                )
            time.sleep(0.25)
        return False

    def switch(self, tx, target):
        old = get_version_dir(self.root)
        old_receipt = install_receipt(old)
        tx = save(
            self.root,
            tx,
            "waiting_idle",
            old_target=f"versions/{old.name}",
            new_target=f"versions/{target.name}",
        )
        if not self.drain(tx):
            upd.clear_maintenance(self.root)
            if self.child and self.child.poll() is not None:
                self.start()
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
            self.start()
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
        tx = save(self.root, tx, "switching", prior_previous=prior_previous)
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
            tx = save(
                self.root,
                tx,
                "rolled_back" if tx.get("pending_action") == "rollback" else "committed",
                pending_action="",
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
        raw = self.root / "update/transaction.json"
        if raw.exists() and (
            not upd.read_json_file(raw)
            or upd.read_json_file(raw).get("state") not in upd.VALID_STATES
        ):
            raise upd.UpdaterError("事务日志损坏，拒绝启动")
        tx = upd.load_transaction(self.root)
        if tx.get("state") in ("switching", "starting", "health_check", "rollback"):
            old = tx.get("old_target")
            if not isinstance(old, str) or not re.fullmatch(r"versions/[0-9A-Za-z.-]+", old):
                raise upd.UpdaterError("恢复事务缺少可信旧版本指针")
            directory = self.root / old
            install_receipt(directory)
            upd.atomic_symlink_replace(self.root / "current", old)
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
                while self.child and self.child.poll() is None and not self.stopping:
                    tx = upd.load_transaction(self.root)
                    if tx.get("pending_action") in ("install", "rollback"):
                        try:
                            with upd.exclusive_updater_lock(self.root):
                                tx = upd.load_transaction(self.root)
                                action = tx.get("pending_action")
                                if action == "install":
                                    tx, target = stage(self.root, tx, fetch=self.fetch)
                                elif action == "rollback":
                                    target = get_version_dir(self.root, "previous")
                                    current = install_receipt(get_version_dir(self.root))
                                    if (
                                        current.get("rollback_safe_to")
                                        != install_receipt(target)["version"]
                                    ):
                                        raise upd.UpdaterError(
                                            "未证明数据向后兼容", code="incompatible_data"
                                        )
                                else:
                                    continue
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
                                    "message": "升级准备失败，当前版本未被替换",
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
