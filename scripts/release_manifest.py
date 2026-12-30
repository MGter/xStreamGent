#!/usr/bin/env python3
"""xsgent Release Manifest 生成、Ed25519 离线签名/验签与依赖轮子预检工具（0046 U1a/U1b）。

零 Core 依赖：可在 CI、打包脚本或离线客户端独立运行。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SIGNATURE_ALGORITHM = "ed25519"
MINIMUM_UPDATER_PROTOCOL = 1
DEFAULT_REPOSITORY = "MGter/xStreamGent"
DEFAULT_CHANNEL = "stable"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class ManifestError(ValueError):
    """Manifest 校验、签名或预检失败。"""


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """生成确定性规范 JSON 字节串（用于 Ed25519 签名与验签）。"""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _load_ed25519() -> tuple[Any, Any]:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover
        raise ManifestError("缺少 cryptography 依赖，无法执行 Ed25519 签名/验签") from exc
    return ed25519, serialization


def generate_ed25519_keypair(
    *,
    key_id: str,
    not_after: str = "2028-12-31T23:59:59Z",
) -> tuple[str, dict[str, Any]]:
    """生成一对 Ed25519 密钥，返回 (private_key_b64, trusted_key_entry)。"""
    ed25519, serialization = _load_ed25519()
    priv = ed25519.Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    priv_b64 = base64.b64encode(priv_raw).decode("ascii")
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    entry = {
        "key_id": key_id,
        "algorithm": SIGNATURE_ALGORITHM,
        "public_key_b64": pub_b64,
        "status": "active",
        "not_after": not_after,
    }
    return priv_b64, entry


def build_manifest(
    *,
    version: str,
    tag: str,
    commit: str,
    assets: list[dict[str, Any]],
    key_id: str,
    release_sequence: int,
    repository: str = DEFAULT_REPOSITORY,
    repository_id: int = 0,
    channel: str = DEFAULT_CHANNEL,
    published_at: str | None = None,
    minimum_updater_protocol: int = MINIMUM_UPDATER_PROTOCOL,
    data_compatibility: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造并校验 schema_version=1 的 release-manifest.json 对象。"""
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "key_id": key_id,
        "repository": repository,
        "repository_id": int(repository_id),
        "version": version.strip(),
        "tag": tag.strip(),
        "commit": commit.strip().lower(),
        "channel": channel.strip(),
        "release_sequence": int(release_sequence),
        "published_at": published_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "minimum_updater_protocol": int(minimum_updater_protocol),
        "data_compatibility": data_compatibility
        or {
            "sessions_schema": 1,
            "settings_schema": 1,
            "downgrade_safe_to": version.strip(),
        },
        "assets": assets,
    }
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: dict[str, Any]) -> None:
    """严格校验 manifest 字段完整性与类型边界。"""
    if not isinstance(manifest, dict):
        raise ManifestError("manifest 必须是 JSON 对象")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ManifestError(f"不支持的 schema_version: {manifest.get('schema_version')!r}")
    for key in ("key_id", "repository", "version", "tag", "commit", "channel", "published_at"):
        val = manifest.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ManifestError(f"manifest 缺少必填字符串字段: {key}")
    if not _TAG_RE.fullmatch(manifest["tag"]):
        raise ManifestError(f"非法 tag 格式: {manifest['tag']!r}")
    if not _HEX40_RE.fullmatch(manifest["commit"]):
        raise ManifestError(f"非法 commit SHA: {manifest['commit']!r}")
    if manifest["channel"] not in ("stable", "preview", "beta", "canary"):
        raise ManifestError(f"非法发布渠道: {manifest['channel']!r}")
    seq = manifest.get("release_sequence")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise ManifestError(f"release_sequence 必须是正整数: {seq!r}")
    min_proto = manifest.get("minimum_updater_protocol")
    if isinstance(min_proto, bool) or not isinstance(min_proto, int) or min_proto <= 0:
        raise ManifestError(f"minimum_updater_protocol 必须是正整数: {min_proto!r}")
    repo_id = manifest.get("repository_id")
    if isinstance(repo_id, bool) or not isinstance(repo_id, int) or repo_id < 0:
        raise ManifestError(f"repository_id 必须是非负整数: {repo_id!r}")
    data_compat = manifest.get("data_compatibility")
    if not isinstance(data_compat, dict):
        raise ManifestError("data_compatibility 必须是对象")
    if manifest["channel"] == "preview":
        if not manifest["tag"].startswith(f"v{manifest['version']}-preview."):
            raise ManifestError("preview tag 必须对应实际包版本")
        predecessor = data_compat.get("downgrade_safe_to_commit")
        if not isinstance(predecessor, str) or not _HEX40_RE.fullmatch(predecessor):
            raise ManifestError("preview 必须确认经过验证的前序完整 commit SHA")
    assets = manifest.get("assets")
    if not isinstance(assets, list) or not assets:
        raise ManifestError("assets 必须是非空列表")
    seen_names: set[str] = set()
    for asset in assets:
        if not isinstance(asset, dict):
            raise ManifestError("asset 条目必须是对象")
        name = asset.get("name")
        if not isinstance(name, str) or not _ASSET_NAME_RE.fullmatch(name):
            raise ManifestError(f"非法资产文件名: {name!r}")
        if name in seen_names:
            raise ManifestError(f"重复的资产名: {name}")
        seen_names.add(name)
        kind = asset.get("kind")
        if kind not in ("linux-bundle", "windows-zip", "windows-installer"):
            raise ManifestError(f"不支持的资产 kind: {kind!r}")
        size = asset.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ManifestError(f"资产 {name} 的 size_bytes 必须是正整数")
        digest = asset.get("sha256")
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            raise ManifestError(f"资产 {name} 的 sha256 格式不合法")
        if not isinstance(asset.get("supported"), bool):
            raise ManifestError(f"资产 {name} 缺少布尔字段 supported")


def sign_manifest(
    manifest: dict[str, Any],
    *,
    private_key_b64: str,
    key_id: str | None = None,
) -> dict[str, Any]:
    """用 Ed25519 私钥对规范化 manifest JSON 签名，返回 .sig 对象。"""
    validate_manifest(manifest)
    effective_key_id = key_id or manifest["key_id"]
    if effective_key_id != manifest["key_id"]:
        raise ManifestError(
            f"签名 key_id ({effective_key_id}) 与 manifest.key_id ({manifest['key_id']}) 不一致"
        )
    ed25519, _ = _load_ed25519()
    try:
        priv_raw = base64.b64decode(private_key_b64.strip(), validate=True)
        priv = ed25519.Ed25519PrivateKey.from_private_bytes(priv_raw)
    except Exception as exc:
        raise ManifestError("无效的 Ed25519 私钥") from exc
    payload = canonical_json_bytes(manifest)
    signature = priv.sign(payload)
    return {
        "schema_version": SCHEMA_VERSION,
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": effective_key_id,
        "manifest_sha256": hashlib.sha256(payload).hexdigest(),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }


def verify_manifest_signature(
    manifest: dict[str, Any],
    signature_doc: dict[str, Any],
    trusted_keys: dict[str, Any],
    *,
    now: datetime | None = None,
    expected_repository: str | None = None,
    expected_channel: str | None = None,
    min_release_sequence: int | None = None,
    updater_protocol: int = MINIMUM_UPDATER_PROTOCOL,
) -> dict[str, Any]:
    """离线验签并执行防降级/防篡改/仓库绑定/协议兼容性校验。"""
    validate_manifest(manifest)
    if not isinstance(signature_doc, dict):
        raise ManifestError("签名文件必须是 JSON 对象")
    if signature_doc.get("algorithm") != SIGNATURE_ALGORITHM:
        raise ManifestError(f"不支持的签名算法: {signature_doc.get('algorithm')!r}")
    sig_key_id = signature_doc.get("key_id")
    if not isinstance(sig_key_id, str) or sig_key_id != manifest["key_id"]:
        raise ManifestError("签名 key_id 与 manifest.key_id 不匹配")

    keys_list = trusted_keys.get("keys") if isinstance(trusted_keys, dict) else None
    if not isinstance(keys_list, list):
        raise ManifestError("trusted_keys.json 缺少 keys 列表")

    matched_key: dict[str, Any] | None = None
    for entry in keys_list:
        if isinstance(entry, dict) and entry.get("key_id") == sig_key_id:
            matched_key = entry
            break
    if matched_key is None:
        raise ManifestError(f"未受信任的签名公钥: {sig_key_id}")
    if matched_key.get("status") != "active":
        raise ManifestError(f"签名公钥已吊销或停用: {sig_key_id}")
    if matched_key.get("algorithm") != SIGNATURE_ALGORITHM:
        raise ManifestError(f"公钥算法不匹配: {matched_key.get('algorithm')!r}")

    not_after = matched_key.get("not_after")
    if isinstance(not_after, str) and not_after.strip():
        check_now = now or datetime.now(UTC)
        expiry = datetime.fromisoformat(not_after.replace("Z", "+00:00"))
        if check_now > expiry:
            raise ManifestError(f"签名公钥已过期: {sig_key_id} (not_after={not_after})")

    payload = canonical_json_bytes(manifest)
    expected_digest = hashlib.sha256(payload).hexdigest()
    if signature_doc.get("manifest_sha256") != expected_digest:
        raise ManifestError("manifest 内容摘要与签名文件不一致")

    ed25519, _ = _load_ed25519()
    try:
        pub_raw = base64.b64decode(
            str(matched_key.get("public_key_b64", "")).strip(), validate=True
        )
        sig_raw = base64.b64decode(
            str(signature_doc.get("signature_b64", "")).strip(), validate=True
        )
        pub = ed25519.Ed25519PublicKey.from_public_bytes(pub_raw)
        pub.verify(sig_raw, payload)
    except Exception as exc:
        raise ManifestError("Ed25519 离线签名验证失败") from exc

    if expected_repository and manifest["repository"] != expected_repository:
        raise ManifestError(
            f"仓库不匹配: 期望 {expected_repository}，实际 {manifest['repository']}"
        )
    if expected_channel and manifest["channel"] != expected_channel:
        raise ManifestError(f"发布渠道不匹配: 期望 {expected_channel}，实际 {manifest['channel']}")
    if manifest["minimum_updater_protocol"] > updater_protocol:
        raise ManifestError(
            f"当前更新器协议版本 {updater_protocol} 低于发布要求 "
            f"{manifest['minimum_updater_protocol']}，请先手动升级 bootstrap"
        )
    if min_release_sequence is not None and manifest["release_sequence"] < min_release_sequence:
        raise ManifestError(
            f"检测到版本回退/重放: release_sequence={manifest['release_sequence']} "
            f"< 最小允许值 {min_release_sequence}"
        )

    return matched_key


def preflight_wheel_hashes(
    requirements_paths: list[Path],
    *,
    allow_sdist_packages: set[str] | None = None,
) -> dict[str, Any]:
    """检查导出的 requirements-*.txt 是否包含哈希与纯轮子/白名单源码包约束。

    检查点：
    1. 每个包条目必须带有至少一个 ``--hash=sha256:...``（防止未锁定/无哈希依赖进入在线安装）。
    2. 若注释或 URL 中显式出现 `.tar.gz` / `.zip` 源码包，除非在 ``allow_sdist_packages``
       白名单内，否则直接拦截，确保客户端 ``--only-binary=:all:`` 不会在无编译工具链机器上失败。
    """
    allowed = {pkg.lower().strip() for pkg in (allow_sdist_packages or set()) if pkg.strip()}
    checked_files: list[str] = []
    missing_hashes: list[str] = []
    sdist_violations: list[str] = []
    package_count = 0

    for req_path in requirements_paths:
        checked_files.append(req_path.name)
        lines = req_path.read_text(encoding="utf-8").splitlines()
        current_pkg: str | None = None
        current_has_hash = False
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("--hash=sha256:"):
                digest = line.removeprefix("--hash=sha256:").rstrip(" \\").strip()
                if _HEX64_RE.fullmatch(digest):
                    current_has_hash = True
                continue
            if line.startswith("-"):
                continue
            if current_pkg is not None and not current_has_hash:
                missing_hashes.append(f"{req_path.name}:{current_pkg}")
            # 解析包名
            token = re.split(r"[=<>!~;@\s\\]", line, maxsplit=1)[0].strip()
            pkg_name = token.split("[", 1)[0].lower()
            current_pkg = pkg_name or line
            package_count += 1
            current_has_hash = "--hash=sha256:" in line
            if (".tar.gz" in line or ".zip" in line) and pkg_name not in allowed:
                sdist_violations.append(f"{req_path.name}:{pkg_name}")
        if current_pkg is not None and not current_has_hash:
            missing_hashes.append(f"{req_path.name}:{current_pkg}")

    if missing_hashes:
        raise ManifestError(f"以下依赖缺少 sha256 哈希锁定: {', '.join(missing_hashes[:10])}")
    if sdist_violations:
        raise ManifestError(
            f"检测到未授权源码包（会破坏 --only-binary=:all:）: {', '.join(sdist_violations[:10])}"
        )
    return {
        "checked_files": checked_files,
        "package_count": package_count,
        "allow_sdist_packages": sorted(allowed),
    }


def _cmd_generate_keypair(args: argparse.Namespace) -> int:
    priv_b64, entry = generate_ed25519_keypair(key_id=args.key_id, not_after=args.not_after)
    if args.private_out:
        out_priv = Path(args.private_out)
        out_priv.parent.mkdir(parents=True, exist_ok=True)
        out_priv.write_text(priv_b64 + "\n", encoding="utf-8")
        os.chmod(out_priv, 0o600)
    if args.trusted_out:
        out_pub = Path(args.trusted_out)
        out_pub.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": SCHEMA_VERSION,
            "repository": DEFAULT_REPOSITORY,
            "repository_id": 1511464444,
            "keys": [entry],
        }
        out_pub.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.private_out and not args.trusted_out:
        print(json.dumps({"private_key_b64": priv_b64, "trusted_key": entry}, indent=2))
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    assets: list[dict[str, Any]] = []
    for spec in args.asset:
        # 格式: kind:path[:supported=true/false]
        parts = spec.split(":")
        if len(parts) < 2:
            raise ManifestError(f"非法 --asset 参数: {spec!r}，格式为 kind:path[:supported]")
        kind = parts[0]
        file_path = Path(parts[1])
        supported = parts[2].lower() != "false" if len(parts) >= 3 else True
        if not file_path.is_file():
            raise ManifestError(f"找不到资产文件: {file_path}")
        entry: dict[str, Any] = {
            "kind": kind,
            "name": file_path.name,
            "size_bytes": file_path.stat().st_size,
            "sha256": sha256_file(file_path),
            "supported": supported,
        }
        if kind == "linux-bundle":
            entry["profiles"] = ["base", "cpp,langs", "web,cpp,langs"]
            entry["allow_sdist_packages"] = list(args.allow_sdist or [])
        assets.append(entry)

    manifest = build_manifest(
        version=args.version,
        tag=args.tag,
        commit=args.commit,
        assets=assets,
        key_id=args.key_id,
        release_sequence=args.release_sequence,
        repository=args.repository,
        repository_id=args.repository_id,
        channel=args.channel,
        published_at=args.published_at,
        data_compatibility={
            "sessions_schema": 1,
            "settings_schema": 1,
            "downgrade_safe_to": args.rollback_safe_to or args.version,
            **(
                {"downgrade_safe_to_commit": args.rollback_safe_to_commit}
                if args.rollback_safe_to_commit
                else {}
            ),
        },
    )
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


def _cmd_sign(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    priv_b64 = args.private_key_b64 or os.environ.get("XSGENT_RELEASE_ED25519_PRIVATE_KEY", "")
    if args.private_key_file:
        priv_b64 = Path(args.private_key_file).read_text(encoding="utf-8").strip()
    if not priv_b64:
        raise ManifestError(
            "未提供 Ed25519 私钥（--private-key-file 或 XSGENT_RELEASE_ED25519_PRIVATE_KEY）"
        )
    sig_doc = sign_manifest(manifest, private_key_b64=priv_b64, key_id=args.key_id)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(sig_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"signed {out}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    sig_doc = json.loads(Path(args.signature).read_text(encoding="utf-8"))
    trusted_keys = json.loads(Path(args.trusted_keys).read_text(encoding="utf-8"))
    matched = verify_manifest_signature(
        manifest,
        sig_doc,
        trusted_keys,
        expected_repository=args.repository,
        expected_channel=args.channel,
        min_release_sequence=args.min_sequence,
    )
    print(
        f"verified {manifest['tag']} ({manifest['commit'][:12]}) "
        f"seq={manifest['release_sequence']} key={matched['key_id']}"
    )
    return 0


def _cmd_preflight(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.requirements]
    report = preflight_wheel_hashes(paths, allow_sdist_packages=set(args.allow_sdist or []))
    print(json.dumps(report, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xsgent Release Manifest 签发与离线验签工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("generate-keypair", help="生成 Ed25519 签名密钥对")
    p_gen.add_argument("--key-id", required=True)
    p_gen.add_argument("--not-after", default="2028-12-31T23:59:59Z")
    p_gen.add_argument("--private-out", default="")
    p_gen.add_argument("--trusted-out", default="")
    p_gen.set_defaults(func=_cmd_generate_keypair)

    p_build = sub.add_parser("build", help="生成 release-manifest.json")
    p_build.add_argument("--version", required=True)
    p_build.add_argument("--tag", required=True)
    p_build.add_argument("--commit", required=True)
    p_build.add_argument("--key-id", required=True)
    p_build.add_argument("--release-sequence", type=int, required=True)
    p_build.add_argument("--repository", default=DEFAULT_REPOSITORY)
    p_build.add_argument("--repository-id", type=int, default=0)
    p_build.add_argument("--channel", default=DEFAULT_CHANNEL)
    p_build.add_argument("--published-at", default=None)
    p_build.add_argument("--asset", action="append", required=True)
    p_build.add_argument("--rollback-safe-to", default="", help="经过验证的上一兼容版本")
    p_build.add_argument("--rollback-safe-to-commit", default="", help="预览版的已验证前序 SHA")
    p_build.add_argument("--allow-sdist", action="append", default=[])
    p_build.add_argument("--output", required=True)
    p_build.set_defaults(func=_cmd_build)

    p_sign = sub.add_parser("sign", help="使用 Ed25519 私钥签署 manifest")
    p_sign.add_argument("--manifest", required=True)
    p_sign.add_argument("--output", required=True)
    p_sign.add_argument("--key-id", default=None)
    p_sign.add_argument("--private-key-file", default="")
    p_sign.add_argument("--private-key-b64", default="")
    p_sign.set_defaults(func=_cmd_sign)

    p_verify = sub.add_parser("verify", help="使用 trusted_keys.json 离线验签 manifest")
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--signature", required=True)
    p_verify.add_argument("--trusted-keys", required=True)
    p_verify.add_argument("--repository", default=None)
    p_verify.add_argument("--channel", default=None)
    p_verify.add_argument("--min-sequence", type=int, default=None)
    p_verify.set_defaults(func=_cmd_verify)

    p_pre = sub.add_parser("preflight-wheels", help="预检 requirements-*.txt 哈希与轮子约束")
    p_pre.add_argument("requirements", nargs="+")
    p_pre.add_argument("--allow-sdist", action="append", default=[])
    p_pre.set_defaults(func=_cmd_preflight)

    ns = parser.parse_args(argv)
    try:
        return int(ns.func(ns))
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
