"""Web 外观预设包（0041 41-B）校验、扫描与只读 HTTP 路由测试。"""

from __future__ import annotations

import hashlib
import json
import os
import struct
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
    PresetValidationError,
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
