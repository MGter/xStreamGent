"""Web 外观预设包（0041 41-B）校验、扫描与只读 HTTP 路由测试。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import stat
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.presets import (
    PresetConflictError,
    PresetError,
    PresetForbiddenError,
    PresetNotFoundError,
    PresetPayloadTooLargeError,
    PresetValidationError,
    delete_preset,
    export_preset,
    import_preset_json,
    import_preset_zip,
    load_preset_catalog,
    read_preset_avatar_asset,
    validate_skin_manifest,
)
from xsgent.web.server import create_app

TOKEN = "p" * 40


def _make_png_bytes(width: int = 2, height: int = 2, *, include_actl: bool = False) -> bytes:
    """构造最小合法静态 PNG（可选注入 acTL 块模拟 APNG）。"""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if include_actl:
        parts.append(_chunk(b"acTL", struct.pack(">II", 2, 0)))
    parts.append(_chunk(b"IDAT", idat))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def _make_animated_webp_bytes() -> bytes:
    """构造带 VP8X 动画标志位的 WebP 头。"""
    vp8x_payload = bytes([0x02, 0, 0, 0, 1, 0, 0, 1, 0, 0])
    body = b"WEBP" + b"VP8X" + struct.pack("<I", len(vp8x_payload)) + vp8x_payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def test_builtin_catalog_completeness(tmp_path: Path) -> None:
    catalog = load_preset_catalog(user_root=tmp_path / "empty-presets")
    assert catalog.warnings == ()

    skin_ids = [skin.id for skin in catalog.skins]
    assert skin_ids == ["nebula", "aurora", "dusk", "jade", "amethyst", "p5r", "prism"]
    assert all(skin.origin == "builtin" for skin in catalog.skins)
    assert all(skin.to_dict()["deletable"] is False for skin in catalog.skins)

    by_id = {skin.id: skin for skin in catalog.skins}
    assert by_id["p5r"].variant == "comic"
    assert by_id["prism"].mode == "light"
    assert by_id["nebula"].mode == "dark"

    group_ids = [group.id for group in catalog.avatar_groups]
    assert group_ids == ["p5r", "ai-girls", "ai-girls-q", "plush", "github"]
    assert [group.name for group in catalog.avatar_groups] == [
        "P5R系列",
        "AI娘系列",
        "AI娘Q版系列",
        "毛绒玩偶",
        "GITHUB系列",
    ]
    total_items = sum(len(group.items) for group in catalog.avatar_groups)
    assert total_items == 32

    payload = catalog.to_dict()
    assert payload["schemaVersion"] == 1
    assert len(payload["revision"]) == 16
    for group_dict in payload["avatarGroups"]:
        assert group_dict["origin"] == "builtin"
        assert group_dict["deletable"] is False
        for item_dict in group_dict["items"]:
            assert item_dict["assetUrl"].startswith(f"/static/avatars/{group_dict['id']}/")


def test_user_skin_and_avatar_discovery_and_revision_determinism(tmp_path: Path) -> None:
    user_root = tmp_path / "presets"
    (user_root / ".staging" / "ignored").mkdir(parents=True)
    (user_root / ".trash" / "ignored").mkdir(parents=True)

    _write_json(
        user_root / "skins" / "my-dark" / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "my-dark",
            "name": "我的深色主题",
            "description": "青色强调",
            "mode": "dark",
            "variant": "standard",
            "order": 15,
            "swatches": ["#101114", "#22d3ee"],
            "tokens": {
                "bg": "#101114",
                "surface": {"rgb": [24, 25, 33], "alpha": 0.9},
                "radius": 8,
            },
        },
    )

    avatar_dir = user_root / "avatars" / "my-pets"
    avatar_dir.mkdir(parents=True)
    png_bytes = _make_png_bytes(16, 16)
    (avatar_dir / "cat.png").write_bytes(png_bytes)
    _write_json(
        avatar_dir / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "my-pets",
            "name": "我的萌宠",
            "order": 5,
            "items": [{"id": "cat", "label": "小猫", "file": "cat.png"}],
        },
    )

    cat1 = load_preset_catalog(user_root=user_root)
    cat2 = load_preset_catalog(user_root=user_root)
    assert cat1.revision == cat2.revision
    assert cat1.warnings == ()

    skin_ids = [s.id for s in cat1.skins]
    assert skin_ids.index("my-dark") == 1  # order 15 between nebula(10) and aurora(20)
    my_dark = next(s for s in cat1.skins if s.id == "my-dark")
    assert my_dark.origin == "user"
    assert my_dark.tokens["surface"] == "rgba(24, 25, 33, 0.9)"
    assert my_dark.tokens["radius"] == 8

    assert cat1.avatar_groups[0].id == "my-pets"
    payload = cat1.to_dict()
    my_pets = payload["avatarGroups"][0]
    assert my_pets["origin"] == "user"
    assert my_pets["deletable"] is True
    assert (
        my_pets["items"][0]["assetUrl"]
        == f"/api/presets/avatars/my-pets/cat?v={hashlib.sha256(png_bytes).hexdigest()[:16]}"
    )

    # Modifying or deleting a pack changes catalog revision deterministically.
    (avatar_dir / "cat.png").write_bytes(_make_png_bytes(32, 32))
    cat3 = load_preset_catalog(user_root=user_root)
    assert cat3.revision != cat1.revision
    cat3_asset = cat3.to_dict()["avatarGroups"][0]["items"][0]["assetUrl"]
    assert cat3_asset != my_pets["items"][0]["assetUrl"]
    # A versioned URL is tied only to that image, not unrelated skin changes.
    (user_root / "skins" / "my-dark" / "manifest.json").unlink()
    cat4 = load_preset_catalog(user_root=user_root)
    assert cat4.revision != cat3.revision
    assert cat4.to_dict()["avatarGroups"][0]["items"][0]["assetUrl"] == cat3_asset


@pytest.mark.parametrize(
    "bad_manifest",
    [
        {"schemaVersion": 2, "kind": "skin", "id": "ok-id", "name": "Bad", "mode": "dark"},
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "Forged",
            "mode": "dark",
            "origin": "builtin",
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "nebula",
            "name": "Override Builtin",
            "mode": "dark",
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "obsidian",
            "name": "Override Alias",
            "mode": "dark",
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "con",
            "name": "Windows Device",
            "mode": "dark",
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "Bad\nControl",
            "mode": "dark",
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "CSS Inject",
            "mode": "dark",
            "tokens": {"bg": "url(https://evil.example/x.png)"},
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "Unknown Token",
            "mode": "dark",
            "tokens": {"red": "#ffffff"},
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "Bad Radius",
            "mode": "dark",
            "tokens": {"radius": 99},
        },
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ok-id",
            "name": "Bool Radius",
            "mode": "dark",
            "tokens": {"radius": True},
        },
    ],
)
def test_skin_manifest_validation_rejects_unsafe_inputs(bad_manifest: dict[str, Any]) -> None:
    with pytest.raises(PresetValidationError):
        validate_skin_manifest(bad_manifest, origin="user")


def test_corrupt_user_packs_emit_warnings_without_breaking_builtins(tmp_path: Path) -> None:
    user_root = tmp_path / "presets"

    # 1. Corrupt JSON skin
    bad_skin = user_root / "skins" / "broken-json"
    bad_skin.mkdir(parents=True)
    (bad_skin / "manifest.json").write_text("{not json", encoding="utf-8")

    # 2. User avatar pack trying SVG
    svg_group = user_root / "avatars" / "bad-svg"
    svg_group.mkdir(parents=True)
    (svg_group / "icon.svg").write_text("<svg></svg>", encoding="utf-8")
    _write_json(
        svg_group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "bad-svg",
            "name": "Bad SVG",
            "items": [{"id": "icon", "label": "Icon", "file": "icon.svg"}],
        },
    )

    # 3. User avatar pack with APNG
    apng_group = user_root / "avatars" / "bad-apng"
    apng_group.mkdir(parents=True)
    (apng_group / "anim.png").write_bytes(_make_png_bytes(4, 4, include_actl=True))
    _write_json(
        apng_group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "bad-apng",
            "name": "Bad APNG",
            "items": [{"id": "anim", "label": "Anim", "file": "anim.png"}],
        },
    )

    # 4. User avatar pack with animated WebP
    webp_group = user_root / "avatars" / "bad-webp"
    webp_group.mkdir(parents=True)
    (webp_group / "anim.webp").write_bytes(_make_animated_webp_bytes())
    _write_json(
        webp_group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "bad-webp",
            "name": "Bad WebP",
            "items": [{"id": "anim", "label": "Anim", "file": "anim.webp"}],
        },
    )

    # 5. User avatar pack with mismatched extension/magic
    fake_group = user_root / "avatars" / "fake-png"
    fake_group.mkdir(parents=True)
    (fake_group / "pic.png").write_bytes(b"not a real png")
    _write_json(
        fake_group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "fake-png",
            "name": "Fake PNG",
            "items": [{"id": "pic", "label": "Pic", "file": "pic.png"}],
        },
    )

    catalog = load_preset_catalog(user_root=user_root)
    assert len(catalog.skins) == 7
    assert len(catalog.avatar_groups) == 5
    warn_ids = {w.id for w in catalog.warnings}
    assert warn_ids == {"broken-json", "bad-svg", "bad-apng", "bad-webp", "fake-png"}
    for warning in catalog.warnings:
        assert str(tmp_path) not in warning.message


def test_symlink_pack_and_asset_rejected(tmp_path: Path) -> None:
    user_root = tmp_path / "presets"
    secret = tmp_path / "secret.png"
    secret.write_bytes(_make_png_bytes(4, 4))

    sym_group = user_root / "avatars" / "sym-pack"
    sym_group.mkdir(parents=True)
    try:
        os.symlink(secret, sym_group / "leak.png")
    except OSError:
        pytest.skip("filesystem does not permit symlinks")
    _write_json(
        sym_group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "sym-pack",
            "name": "Sym Pack",
            "items": [{"id": "leak", "label": "Leak", "file": "leak.png"}],
        },
    )

    catalog = load_preset_catalog(user_root=user_root)
    assert all(g.id != "sym-pack" for g in catalog.avatar_groups)
    assert any(w.id == "sym-pack" for w in catalog.warnings)
    assert read_preset_avatar_asset("sym-pack", "leak", user_root=user_root) is None


def test_http_presets_routes_auth_and_controlled_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("XSGENT_HOME", str(home))

    user_avatar_dir = home / "presets" / "avatars" / "custom-pack"
    user_avatar_dir.mkdir(parents=True)
    png_bytes = _make_png_bytes(8, 8)
    (user_avatar_dir / "fox.png").write_bytes(png_bytes)
    _write_json(
        user_avatar_dir / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "custom-pack",
            "name": "自定义狐狸",
            "items": [{"id": "fox", "label": "小狐", "file": "fox.png"}],
        },
    )

    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    hub = Hub(settings=settings, root=tmp_path, store=SessionStore())
    app = create_app(hub, TOKEN)
    with TestClient(app) as client:
        # Unauthenticated requests must be rejected
        assert client.get("/api/presets").status_code == 401
        assert client.get("/api/presets/avatars/custom-pack/fox").status_code == 401

        # Authenticate via login endpoint
        login = client.post(
            "/login",
            data={"token": TOKEN},
            headers={"origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login.status_code == 303

        resp = client.get("/api/presets")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "private, no-cache"
        body = resp.json()
        assert body["schemaVersion"] == 1
        assert len(body["skins"]) == 7
        assert len(body["avatarGroups"]) == 6
        assert str(home) not in resp.text

        custom_group = next(g for g in body["avatarGroups"] if g["id"] == "custom-pack")
        asset_url = custom_group["items"][0]["assetUrl"]
        digest = hashlib.sha256(png_bytes).hexdigest()[:16]
        assert asset_url == f"/api/presets/avatars/custom-pack/fox?v={digest}"

        # Controlled user avatar endpoint serves verified PNG with nosniff
        img_resp = client.get(asset_url)
        assert img_resp.status_code == 200
        assert img_resp.content == png_bytes
        assert img_resp.headers["content-type"] == "image/png"
        assert img_resp.headers["x-content-type-options"] == "nosniff"
        assert "immutable" in img_resp.headers["cache-control"]

        # Without ?v= returns private, no-cache
        img_nov = client.get("/api/presets/avatars/custom-pack/fox")
        assert img_nov.status_code == 200
        assert img_nov.headers["cache-control"] == "private, no-cache"

        assert client.get("/api/presets/avatars/custom-pack/fox?v=stale").status_code == 404

        # Unknown ID or traversal returns 404
        assert client.get("/api/presets/avatars/custom-pack/missing").status_code == 404
        assert client.get("/api/presets/avatars/unknown/fox").status_code == 404

        # User assets are NOT mounted under /static
        assert client.get("/static/avatars/custom-pack/fox.png").status_code == 404


@pytest.mark.parametrize(
    "field,value",
    [
        ("mode", []),
        ("variant", {}),
        ("name", "\ud800"),
        ("tokens", {"radius": 10**400}),
        ("tokens", {"surface": {"rgb": [1, 2, 3], "alpha": 10**400}}),
    ],
)
def test_malformed_user_manifest_isolated(tmp_path: Path, field: str, value: Any) -> None:
    root = tmp_path / "presets"
    manifest = {
        "schemaVersion": 1,
        "kind": "skin",
        "id": "broken",
        "name": "Broken",
        "mode": "dark",
        field: value,
    }
    path = root / "skins" / "broken" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    catalog = load_preset_catalog(user_root=root)
    assert len(catalog.skins) == 7
    assert [warning.id for warning in catalog.warnings] == ["broken"]


def test_duplicate_keys_and_hardlink_rejected(tmp_path: Path) -> None:
    root = tmp_path / "presets"
    path = root / "skins" / "broken" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"schemaVersion":1,"schemaVersion":1}', encoding="utf-8")
    image = tmp_path / "source.png"
    image.write_bytes(_make_png_bytes())
    group = root / "avatars" / "linked"
    group.mkdir(parents=True)
    try:
        os.link(image, group / "source.png")
    except OSError:
        pytest.skip("filesystem does not support hard links")
    _write_json(
        group / "manifest.json",
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "linked",
            "name": "Linked",
            "items": [{"id": "image", "label": "Image", "file": "source.png"}],
        },
    )
    catalog = load_preset_catalog(user_root=root)
    assert {w.id for w in catalog.warnings} == {"linked", "broken"}
    assert read_preset_avatar_asset("linked", "image", user_root=root) is None


def test_symlink_user_root_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "outside"
    manifest = root / "skins" / "external" / "manifest.json"
    _write_json(
        manifest,
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "external",
            "name": "External",
            "mode": "dark",
        },
    )
    user_root = tmp_path / "presets"
    try:
        user_root.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem does not permit directory symlinks")
    catalog = load_preset_catalog(user_root=user_root)
    assert not any(s.id == "external" for s in catalog.skins)


def _build_zip(entries: dict[str, bytes], *, symlink_names: set[str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if symlink_names and name in symlink_names:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            else:
                info.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(info, data)
    return buf.getvalue()


def test_import_export_delete_json_skin_and_concurrency(tmp_path: Path) -> None:
    user_root = tmp_path / "presets"
    skin_payload = json.dumps(
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "cyber-comic",
            "name": "赛博漫画",
            "mode": "dark",
            "variant": "comic",
            "order": 65,
            "tokens": {"bg": "#09090d", "primary": "#00e5ff", "accent": "#ff4081", "radius": 4},
        }
    ).encode()

    # Concurrent import of same ID: exactly 1 succeeds, 1 raises PresetConflictError
    def _try_import() -> str:
        try:
            res = import_preset_json(skin_payload, user_root=user_root)
            return f"ok:{res.id}"
        except PresetConflictError:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(f.result() for f in [pool.submit(_try_import), pool.submit(_try_import)])
    assert outcomes == ["conflict", "ok:cyber-comic"]

    # Export and re-import into a fresh root
    exported_bytes, media_type, filename = export_preset("skin", "cyber-comic", user_root=user_root)
    assert media_type.startswith("application/json")
    assert filename == "cyber-comic.skin.json"

    fresh_root = tmp_path / "fresh-presets"
    reimported = import_preset_json(exported_bytes, user_root=fresh_root)
    assert reimported.id == "cyber-comic"
    cat_a = load_preset_catalog(user_root=user_root)
    cat_b = load_preset_catalog(user_root=fresh_root)
    assert cat_a.revision == cat_b.revision

    # Builtin delete is forbidden; user delete succeeds once then 404
    with pytest.raises(PresetForbiddenError):
        delete_preset("skin", "nebula", user_root=user_root)
    deleted = delete_preset("skin", "cyber-comic", user_root=user_root)
    assert deleted.id == "cyber-comic"
    with pytest.raises(PresetNotFoundError):
        delete_preset("skin", "cyber-comic", user_root=user_root)


def test_zip_import_security_matrix_and_roundtrip(tmp_path: Path) -> None:
    user_root = tmp_path / "presets"
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("do-not-touch", encoding="utf-8")

    png = _make_png_bytes(16, 16)
    valid_manifest = json.dumps(
        {
            "schemaVersion": 1,
            "kind": "avatars",
            "id": "team-pets",
            "name": "萌宠小队",
            "items": [{"id": "cat", "label": "小猫", "file": "cat.png"}],
        }
    ).encode()

    # 1. Path traversal rejected
    with pytest.raises(PresetValidationError):
        import_preset_zip(
            _build_zip({"manifest.json": valid_manifest, "../escape.png": png}),
            user_root=user_root,
        )

    # 2. Symlink entry in ZIP rejected
    with pytest.raises(PresetValidationError):
        import_preset_zip(
            _build_zip(
                {"manifest.json": valid_manifest, "cat.png": png},
                symlink_names={"cat.png"},
            ),
            user_root=user_root,
        )

    # 3. Undeclared extra file rejected
    with pytest.raises(PresetValidationError):
        import_preset_zip(
            _build_zip({"manifest.json": valid_manifest, "cat.png": png, "extra.png": png}),
            user_root=user_root,
        )

    # 4. High compression ratio ZIP bomb rejected
    bomb_bytes = b"\x00" * (1024 * 1024)
    with pytest.raises(PresetPayloadTooLargeError):
        import_preset_zip(
            _build_zip({"manifest.json": valid_manifest, "cat.png": bomb_bytes}),
            user_root=user_root,
        )

    # Verify staging is clean and sentinel untouched after failed imports
    staging = user_root / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"

    # 5. Valid ZIP import -> export -> re-import round-trip
    valid_zip = _build_zip({"manifest.json": valid_manifest, "cat.png": png})
    res = import_preset_zip(valid_zip, user_root=user_root)
    assert res.kind == "avatars"
    assert res.id == "team-pets"

    exported_zip, media_type, filename = export_preset("avatars", "team-pets", user_root=user_root)
    assert media_type == "application/zip"
    assert filename == "team-pets.xsgent-preset.zip"

    fresh_root = tmp_path / "fresh-avatars"
    reimported = import_preset_zip(exported_zip, user_root=fresh_root)
    assert reimported.id == "team-pets"
    assert (
        load_preset_catalog(user_root=user_root).revision
        == load_preset_catalog(user_root=fresh_root).revision
    )


def test_http_presets_import_export_delete_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("XSGENT_HOME", str(home))

    # Active user avatar & identity must never be touched by preset operations
    active_avatar = home / "avatars" / "user.png"
    active_avatar.parent.mkdir(parents=True, exist_ok=True)
    active_avatar.write_bytes(_make_png_bytes(4, 4))
    identity_file = home / "identity.json"
    identity_file.write_text('{"userName":"Alice"}', encoding="utf-8")

    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    hub = Hub(settings=settings, root=tmp_path, store=SessionStore())
    app = create_app(hub, TOKEN)

    skin_body = json.dumps(
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": "ocean-night",
            "name": "深海夜色",
            "mode": "dark",
            "tokens": {"bg": "#08121e", "primary": "#38bdf8", "radius": 10},
        }
    ).encode()

    with TestClient(app) as client:
        # Unauthenticated writes & export rejected
        assert client.post("/api/presets/import", content=skin_body).status_code == 401
        assert client.get("/api/presets/skin/nebula/export").status_code == 401
        assert client.delete("/api/presets/skin/nebula").status_code == 401

        login = client.post(
            "/login",
            data={"token": TOKEN},
            headers={"origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login.status_code == 303

        # Cross-origin write rejected with 403
        cross = client.post(
            "/api/presets/import",
            content=skin_body,
            headers={"content-type": "application/json", "origin": "https://evil.example"},
        )
        assert cross.status_code == 403

        # Unsupported content type -> 415
        bad_ct = client.post(
            "/api/presets/import",
            content=b"hello",
            headers={"content-type": "text/plain", "origin": "http://testserver"},
        )
        assert bad_ct.status_code == 415

        # Valid JSON skin import -> 201
        ok = client.post(
            "/api/presets/import",
            content=skin_body,
            headers={"content-type": "application/json", "origin": "http://testserver"},
        )
        assert ok.status_code == 201
        assert ok.json()["id"] == "ocean-night"

        # Duplicate import -> 409
        dup = client.post(
            "/api/presets/import",
            content=skin_body,
            headers={"content-type": "application/json", "origin": "http://testserver"},
        )
        assert dup.status_code == 409

        # Export skin -> 200 attachment JSON
        exp = client.get("/api/presets/skin/ocean-night/export")
        assert exp.status_code == 200
        assert 'filename="ocean-night.skin.json"' in exp.headers["content-disposition"]
        assert exp.headers["x-content-type-options"] == "nosniff"
        assert exp.json()["id"] == "ocean-night"

        # Avatar export must not be caught by the dynamic asset route.
        avatar_export = client.get("/api/presets/avatars/github/export")
        assert avatar_export.status_code == 200
        assert avatar_export.content.startswith(b"PK")

        # Builtin delete -> 403
        del_builtin = client.delete(
            "/api/presets/skin/nebula",
            headers={"origin": "http://testserver"},
        )
        assert del_builtin.status_code == 403

        # User delete -> 200, repeat -> 404
        del_ok = client.delete(
            "/api/presets/skin/ocean-night",
            headers={"origin": "http://testserver"},
        )
        assert del_ok.status_code == 200
        del_again = client.delete(
            "/api/presets/skin/ocean-night",
            headers={"origin": "http://testserver"},
        )
        assert del_again.status_code == 404

    # Active avatar & identity untouched
    assert active_avatar.exists()
    assert identity_file.read_text(encoding="utf-8") == '{"userName":"Alice"}'


def _skin_body(preset_id: str = "test-theme") -> bytes:
    return json.dumps(
        {
            "schemaVersion": 1,
            "kind": "skin",
            "id": preset_id,
            "name": "Test Skin",
            "mode": "dark",
            "variant": "comic",
            "tokens": {"bg": "#121314", "line": {"rgb": [1, 2, 3], "alpha": 0.3}},
        }
    ).encode()


def test_rgba_and_builtin_palette_portable_export(tmp_path: Path) -> None:
    root = tmp_path / "presets"
    imported = import_preset_json(_skin_body(), user_root=root)
    catalog = load_preset_catalog(user_root=root)
    assert imported.revision == catalog.revision
    skin = next(s for s in catalog.skins if s.id == imported.id)
    assert skin.tokens["line"] == "rgba(1, 2, 3, 0.3)"
    exported, _, _ = export_preset("skin", imported.id, user_root=root)
    assert json.loads(exported)["tokens"]["line"] == {"rgb": [1, 2, 3], "alpha": 0.3}
    assert (
        import_preset_json(exported, user_root=tmp_path / "another").revision == imported.revision
    )
    for skin in catalog.skins:
        if skin.origin != "builtin":
            continue
        data, _, _ = export_preset("skin", skin.id, user_root=root)
        manifest = json.loads(data)
        assert "primary" in manifest["tokens"]
        manifest["id"] = f"clone-{skin.id}"
        import_preset_json(json.dumps(manifest).encode(), user_root=root)


@pytest.mark.parametrize("dir_name", ["root", "skins", ".staging", ".trash"])
def test_mutation_rejects_redirected_storage(tmp_path: Path, dir_name: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    root = tmp_path / "presets"
    if dir_name != "root":
        root.mkdir()
    redirected = root if dir_name == "root" else root / dir_name
    try:
        redirected.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem does not permit directory symlinks")
    with pytest.raises(PresetError):
        import_preset_json(_skin_body(), user_root=root)
    if dir_name == ".trash":
        redirected.unlink()
        import_preset_json(_skin_body(), user_root=root)
        redirected.symlink_to(outside, target_is_directory=True)
        with pytest.raises(PresetError):
            delete_preset("skin", "test-theme", user_root=root)
        assert (root / "skins" / "test-theme").is_dir()
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "unchanged"


def test_duplicate_manifest_and_reserved_zip_names(tmp_path: Path) -> None:
    root = tmp_path / "presets"
    with pytest.raises(PresetValidationError):
        import_preset_json(b'{"schemaVersion":1,"schemaVersion":1}', user_root=root)
    with pytest.raises(PresetValidationError):
        import_preset_zip(
            _build_zip({"manifest.json": b'{"kind":"skin","kind":"skin"}'}), user_root=root
        )
    with pytest.raises(PresetValidationError):
        import_preset_zip(
            _build_zip({"manifest.json": _skin_body(), "con.foo.png": b"x"}), user_root=root
        )
    assert not (root / "skins" / "test-theme").exists()


def test_builtin_svg_export_is_portable_static_png(tmp_path: Path) -> None:
    root = tmp_path / "presets"
    payload, _, _ = export_preset("avatars", "github", user_root=root)
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        entries = {n: zf.read(n) for n in zf.namelist()}
    manifest = json.loads(entries["manifest.json"])
    assert len(manifest["items"]) == 6
    assert all(item["file"].endswith(".png") for item in manifest["items"])
    manifest["id"] = "github-clone"
    entries["manifest.json"] = json.dumps(manifest).encode()
    assert import_preset_zip(_build_zip(entries), user_root=root).id == "github-clone"


@pytest.mark.parametrize(
    "tokens",
    [
        {"bg": "#111111", "fg": "#111111"},
        {"fg": {"rgb": [255, 255, 255], "alpha": 0}},
        {"red": "#ffffff"},
        {"primary": "#ffffff", "on-primary": "#ffffff"},
    ],
)
def test_custom_skin_rejects_unreadable_or_semantic_override(tokens: dict[str, Any]) -> None:
    manifest = json.loads(_skin_body())
    manifest["tokens"] = tokens
    with pytest.raises(PresetValidationError):
        validate_skin_manifest(manifest, origin="user")


def test_preset_cross_process_import_conflict(tmp_path: Path) -> None:
    root = tmp_path / "presets"
    manifest = tmp_path / "input.json"
    manifest.write_bytes(_skin_body("cross-process"))
    script = """
import sys
from pathlib import Path
from xsgent.web.presets import import_preset_json, PresetConflictError
try:
    import_preset_json(Path(sys.argv[1]).read_bytes(), user_root=Path(sys.argv[2]))
    print("ok")
except PresetConflictError:
    print("conflict")
"""
    commands = [sys.executable, "-c", script, str(manifest), str(root)]
    with (
        subprocess.Popen(commands, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as a,
        subprocess.Popen(commands, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as b,
    ):
        try:
            out_a, err_a = a.communicate(timeout=30)
            out_b, err_b = b.communicate(timeout=30)
        finally:
            for proc in (a, b):
                if proc.poll() is None:
                    proc.kill()
        assert a.returncode == b.returncode == 0, (err_a, err_b)
    assert sorted([out_a.strip(), out_b.strip()]) == ["conflict", "ok"]
    assert [p.name for p in (root / "skins").iterdir()] == ["cross-process"]
    assert list((root / ".staging").iterdir()) == []


def test_delete_does_not_follow_redirected_kind_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    target = outside / "test-theme"
    target.mkdir(parents=True)
    sentinel = target / "manifest.json"
    sentinel.write_bytes(_skin_body())
    root = tmp_path / "presets"
    root.mkdir()
    try:
        (root / "skins").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem does not permit directory symlinks")
    with pytest.raises(PresetForbiddenError):
        delete_preset("skin", "test-theme", user_root=root)
    assert sentinel.read_bytes() == _skin_body()


def test_static_asset_version_tracks_nested_presets_and_ignores_vendor_and_user_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """41-F：assetVersion 覆盖嵌套 skins/avatars/variants 增删改，忽略 vendor 与用户目录。"""
    from xsgent.web.ops.sessions import compute_static_asset_version

    static_dir = tmp_path / "static"
    (static_dir / "index.html").parent.mkdir(parents=True, exist_ok=True)
    (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    (static_dir / "app.css").write_text("body {}", encoding="utf-8")
    (static_dir / "js").mkdir()
    (static_dir / "js" / "app.js").write_text("console.log(1);", encoding="utf-8")
    (static_dir / "variants").mkdir()
    (static_dir / "variants" / "comic.css").write_text(":root {}", encoding="utf-8")
    (static_dir / "skins" / "nebula").mkdir(parents=True)
    skin_manifest = static_dir / "skins" / "nebula" / "manifest.json"
    skin_manifest.write_text('{"id":"nebula"}', encoding="utf-8")
    (static_dir / "avatars" / "plush").mkdir(parents=True)
    avatar_img = static_dir / "avatars" / "plush" / "a.png"
    avatar_img.write_bytes(_make_png_bytes(4, 4))
    (static_dir / "vendor").mkdir()
    vendor_file = static_dir / "vendor" / "lib.js"
    vendor_file.write_text("/* vendor */", encoding="utf-8")

    v0 = compute_static_asset_version(static_dir)
    assert len(v0) == 16

    # 修改 vendor 或 XSGENT_HOME/presets 不应改变静态资产版本
    vendor_file.write_text("/* vendor v2 with different size */", encoding="utf-8")
    user_presets = tmp_path / "home" / "presets" / "skins" / "u1"
    user_presets.mkdir(parents=True)
    (user_presets / "manifest.json").write_text('{"id":"u1"}', encoding="utf-8")
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    assert compute_static_asset_version(static_dir) == v0

    # 修改嵌套皮肤 manifest 应触发变化
    skin_manifest.write_text('{"id":"nebula","v":2}', encoding="utf-8")
    v1 = compute_static_asset_version(static_dir)
    assert v1 != v0

    # 新增嵌套头像图片应触发变化
    extra_img = static_dir / "avatars" / "plush" / "b.png"
    extra_img.write_bytes(_make_png_bytes(4, 4))
    v2 = compute_static_asset_version(static_dir)
    assert v2 != v1

    # 删除嵌套头像图片也应触发变化（回归：旧 max(mtime) 无法识别删文件）
    extra_img.unlink()
    v3 = compute_static_asset_version(static_dir)
    assert v3 != v2
    assert v3 == v1
    # 同尺寸、同 mtime 的内容替换也应改变版本（安装包可保留时间戳）。
    previous = skin_manifest.stat()
    skin_manifest.write_text('{"id":"nebula","v":3}', encoding="utf-8")
    os.utime(skin_manifest, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert compute_static_asset_version(static_dir) != v3


def test_stored_zip_avatar_pack_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """41-E：验证前端零依赖 STORE（无压缩）ZIP 格式可被 import_preset_zip 完整接受并加载。"""
    user_home = tmp_path / "xsgent-home"
    monkeypatch.setenv("XSGENT_HOME", str(user_home))

    manifest = {
        "schemaVersion": 1,
        "kind": "avatars",
        "id": "stored-pack",
        "name": "无压缩头像组",
        "description": "模拟前端 buildStoredZip 输出",
        "items": [
            {"id": "one", "label": "一号", "file": "one.png"},
            {"id": "two", "label": "二号", "file": "two.png"},
        ],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        zf.writestr("one.png", _make_png_bytes(8, 8))
        zf.writestr("two.png", _make_png_bytes(10, 10))

    result = import_preset_zip(buf.getvalue(), user_root=user_home / "presets")
    assert result.kind == "avatars"
    assert result.id == "stored-pack"

    catalog = load_preset_catalog(user_root=user_home / "presets")
    found = [g for g in catalog.avatar_groups if g.id == "stored-pack"]
    assert len(found) == 1
    assert [it.label for it in found[0].items] == ["一号", "二号"]


def test_builtin_package_manager_hardlinks_are_readable(tmp_path: Path) -> None:
    """uv 等包管理器可硬链接可信发行资源；用户目录仍拒绝硬链接。"""
    import shutil

    from xsgent.web.presets import default_builtin_presets_root

    builtin = tmp_path / "static"
    user = tmp_path / "user"
    source = tmp_path / "cache"
    shutil.copytree(default_builtin_presets_root(), source, ignore=shutil.ignore_patterns("vendor"))
    try:
        shutil.copytree(source, builtin, copy_function=os.link)
    except OSError as exc:
        pytest.skip(f"environment does not support hardlinks: {exc}")
    catalog = load_preset_catalog(builtin_root=builtin, user_root=user)
    assert catalog.warnings == ()
    assert len(catalog.skins) == 7
    assert sum(len(group.items) for group in catalog.avatar_groups) == 32
    for group in catalog.avatar_groups:
        for item in group.items:
            assert read_preset_avatar_asset(
                group.id, item.id, builtin_root=builtin, user_root=user
            )
        assert export_preset(
            "avatars", group.id, builtin_root=builtin, user_root=user
        )[0].startswith(b"PK")
    for skin in catalog.skins:
        assert export_preset(
            "skin", skin.id, builtin_root=builtin, user_root=user
        )[0].startswith(b"{")
