"""设计 0050 Phase 0：Web 静态资源动态解析与免重启热替换测试。"""

from __future__ import annotations

import json
from pathlib import Path

from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from xsgent.web.static_assets import (
    DynamicStaticFiles,
    compute_static_revision,
    resolve_static_dir,
)


def _make_static_tree(root: Path, css: str, *, revision: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text("<!doctype html><title>ok</title>\n", encoding="utf-8")
    (root / "app.css").write_text(css, encoding="utf-8")
    if revision:
        (root / "asset-manifest.json").write_text(
            json.dumps({"revision": revision}), encoding="utf-8"
        )
    root.chmod(0o700)
    for item in root.iterdir():
        item.chmod(0o600)
    return root


def test_dynamic_static_files_hot_swaps_without_restart(tmp_path: Path) -> None:
    builtin = _make_static_tree(tmp_path / "builtin", "body{color:black}")
    v1 = _make_static_tree(tmp_path / "versions" / "v1", "body{color:red}", revision="rev-1")
    v2 = _make_static_tree(tmp_path / "versions" / "v2", "body{color:blue}", revision="rev-2")
    current = tmp_path / "current"

    app = Starlette(routes=[Mount("/static", DynamicStaticFiles(builtin, override_dir=current))])
    with TestClient(app) as client:
        # 1. 无覆盖目录时安全回退内置目录
        resp0 = client.get("/static/app.css")
        assert resp0.status_code == 200
        assert resp0.text == "body{color:black}"
        assert resp0.headers["x-xsgent-assets-rev"] == compute_static_revision(builtin)

        # 2. 指向 v1 软链后免重启立刻生效
        current.symlink_to(v1)
        resp1 = client.get("/static/app.css")
        assert resp1.status_code == 200
        assert resp1.text == "body{color:red}"
        assert resp1.headers["x-xsgent-assets-rev"] == "rev-1"

        # 3. 原子切换至 v2 软链后再次免重启生效
        tmp_link = tmp_path / "current.tmp"
        tmp_link.symlink_to(v2)
        tmp_link.replace(current)
        resp2 = client.get("/static/app.css")
        assert resp2.status_code == 200
        assert resp2.text == "body{color:blue}"
        assert resp2.headers["x-xsgent-assets-rev"] == "rev-2"


def test_resolve_static_dir_falls_back_on_missing_entry_or_unsafe_mode(tmp_path: Path) -> None:
    builtin = _make_static_tree(tmp_path / "builtin", "body{}")
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir(mode=0o700)
    (incomplete / "index.html").write_text("ok", encoding="utf-8")
    root, source = resolve_static_dir(builtin, override_dir=incomplete)
    assert root == builtin.resolve()
    assert source == "builtin"

    unsafe = _make_static_tree(tmp_path / "unsafe", "body{color:green}")
    unsafe.chmod(0o777)
    root2, source2 = resolve_static_dir(builtin, override_dir=unsafe)
    assert root2 == builtin.resolve()
    assert source2 == "builtin"
