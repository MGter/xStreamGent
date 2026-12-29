"""仓库级单源契约测试：版本号同步、设计与决策编号唯一、分支包公开导出完整。"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path

import xsgent
import xsgent.agent.branch as branch_pkg
from xsgent.agent.verification import validate_module_map

REPO_ROOT = Path(__file__).resolve().parents[1]
NUMBERED_DOC_PATTERN = re.compile(r"^(\d{4})-.*\.md$")


def _numbered_prefixes(directory: Path) -> list[str]:
    """返回目录下带 4 位编号前缀的文档编号；目录不存在或为空时返回空列表。"""
    if not directory.is_dir():
        return []
    prefixes: list[str] = []
    for path in sorted(directory.iterdir()):
        match = NUMBERED_DOC_PATTERN.match(path.name)
        if match and path.is_file():
            prefixes.append(match.group(1))
    return prefixes


def _duplicates(values: Iterable[str]) -> list[str]:
    """返回出现超过一次的值，按首次重复顺序列出。"""
    seen: set[str] = set()
    duplicates: list[str] = []
    for value in values:
        if value in seen and value not in duplicates:
            duplicates.append(value)
        seen.add(value)
    return duplicates


def test_version_single_source_synced() -> None:
    """pyproject.toml 的版本号与包内 __version__ 保持一致。"""
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["version"] == xsgent.__version__
    with (REPO_ROOT / "uv.lock").open("rb") as handle:
        lock = tomllib.load(handle)
    project = [p for p in lock["package"] if p["name"] == data["project"]["name"]]
    assert len(project) == 1 and project[0]["version"] == xsgent.__version__


def test_design_and_decision_numbers_unique() -> None:
    """docs/designs 与 docs/decisions 各自不存在重复的 4 位编号前缀。"""
    for relative in ("docs/designs", "docs/decisions"):
        prefixes = _numbered_prefixes(REPO_ROOT / relative)
        duplicated = _duplicates(prefixes)
        assert duplicated == [], f"{relative} 存在重复编号：{duplicated}"


def test_harness_module_map_valid() -> None:
    """设计 0028 功能地图：路径/层级/守卫测试真实存在，无绝对路径与凭据片段。"""
    assert validate_module_map(REPO_ROOT) == []


def test_branch_package_public_exports_complete() -> None:
    """branch 包 __all__ 中每个符号都能通过 getattr 访问且无重复导出。"""
    exported: list[str] = list(branch_pkg.__all__)
    assert exported, "branch 包 __all__ 不应为空"
    assert len(exported) == len(set(exported)), "__all__ 中存在重复符号"
    inaccessible: list[str] = []
    for name in exported:
        try:
            getattr(branch_pkg, name)
        except AttributeError:
            inaccessible.append(name)
    assert inaccessible == [], f"__all__ 中存在无法访问的符号：{inaccessible}"


def test_retired_reference_http_service_not_packaged() -> None:
    """0044：独立练习服务不能再次进入正式入口或依赖集合。"""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = project["project"]["scripts"]
    assert scripts["xsgent"] == "xsgent.cli:main"
    assert scripts["xsgent-desktop"] == "xsgent.desktop.app:main"
    assert "xsgent-service" not in scripts
    assert "service" not in project["project"]["optional-dependencies"]
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert not {"fastapi", "redis", "aiomysql", "pymysql"} & {
        pkg["name"] for pkg in lock["package"]
    }
    assert not (REPO_ROOT / "src/xsgent/service/api.py").exists()
    assert not (REPO_ROOT / "deploy/docker-compose.yml").exists()
