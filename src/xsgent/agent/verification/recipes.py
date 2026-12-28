"""复用型项目验证配方（.xsgent/verify.json）：按路径匹配、SHA-256 信任校验与沉淀写入。"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent.config import xsgent_home

RECIPE_FILENAME = "verify.json"

def _match_single_glob(rel_path: str, pattern: str) -> bool:
    norm_path = rel_path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if not norm_pat:
        return False
    if "**" not in norm_pat:
        return fnmatch.fnmatchcase(norm_path, norm_pat)
    out = ["^"]
    i = 0
    while i < len(norm_pat):
        if norm_pat[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif norm_pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm_pat[i]))
            i += 1
    out.append("$")
    return re.match("".join(out), norm_path) is not None
LOCAL_RECIPE_FILENAME = "verify.local.json"
TRUSTED_RECIPES_FILENAME = "trusted_recipes.json"


@dataclass(frozen=True)
class VerifyRecipe:
    """一条可复用的项目级验证配方。"""

    id: str
    command: str
    description: str = ""
    paths: tuple[str, ...] = ()
    timeout_seconds: int = 180
    kind: str = "build"
    auto_run_on_gate: bool = True
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "description": self.description,
            "paths": list(self.paths),
            "command": self.command,
            "timeout_seconds": self.timeout_seconds,
            "kind": self.kind,
            "auto_run_on_gate": self.auto_run_on_gate,
        }
        return data


def _parse_recipe_file(path: Path) -> list[VerifyRecipe]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = raw.get("recipes") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    result: list[VerifyRecipe] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        cmd = str(item.get("command") or "").strip()
        if not rid or not cmd:
            continue
        raw_paths = item.get("paths")
        paths = (
            tuple(str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip())
            if isinstance(raw_paths, list)
            else ()
        )
        timeout = item.get("timeout_seconds", 180)
        try:
            timeout_int = max(10, min(3600, int(timeout)))
        except (TypeError, ValueError):
            timeout_int = 180
        result.append(
            VerifyRecipe(
                id=rid,
                command=cmd,
                description=str(item.get("description") or "").strip(),
                paths=paths,
                timeout_seconds=timeout_int,
                kind=str(item.get("kind") or "build").strip() or "build",
                auto_run_on_gate=bool(item.get("auto_run_on_gate", True)),
                source=path.name,
            )
        )
    return result


def load_verify_recipes(root: Path) -> list[VerifyRecipe]:
    """加载 .xsgent/verify.json 与 .xsgent/verify.local.json（同 id 时 local 覆盖）。"""
    resolved = root.resolve()
    by_id: dict[str, VerifyRecipe] = {}
    for fname in (RECIPE_FILENAME, LOCAL_RECIPE_FILENAME):
        for recipe in _parse_recipe_file(resolved / ".xsgent" / fname):
            by_id[recipe.id] = recipe
    return list(by_id.values())


def match_verify_recipes(
    recipes: Sequence[VerifyRecipe],
    changed_paths: Sequence[str],
    *,
    root: Path | None = None,
) -> list[VerifyRecipe]:
    """按改动文件路径筛选命中的验证配方（无 paths 视为仓库级通用验证）。"""
    rel_paths: list[str] = []
    resolved_root = root.resolve() if root is not None else None
    for raw in changed_paths:
        text = str(raw).strip()
        if not text:
            continue
        if resolved_root is not None:
            p = Path(text)
            if p.is_absolute():
                try:
                    text = p.resolve().relative_to(resolved_root).as_posix()
                except ValueError:
                    text = p.as_posix()
        rel_paths.append(text.replace("\\", "/").lstrip("./"))

    matched: list[VerifyRecipe] = []
    for recipe in recipes:
        if not recipe.paths:
            matched.append(recipe)
            continue
        if any(
            _match_single_glob(rp, pattern)
            for rp in rel_paths
            for pattern in recipe.paths
        ):
            matched.append(recipe)
    return matched


def recipe_command_hash(recipe: VerifyRecipe) -> str:
    """计算配方 command 的 SHA-256，用于检测变更并触发重新审批。"""
    return hashlib.sha256(recipe.command.strip().encode("utf-8")).hexdigest()


def trusted_recipes_path() -> Path:
    return xsgent_home() / TRUSTED_RECIPES_FILENAME


def _load_trust_map() -> dict[str, str]:
    path = trusted_recipes_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _trust_key(root: Path, recipe_id: str) -> str:
    return f"{root.resolve().as_posix()}::{recipe_id}"


def is_recipe_trusted(root: Path, recipe: VerifyRecipe) -> bool:
    """仅当记录的 SHA-256 与当前 command 完全一致时视为已信任。"""
    trust_map = _load_trust_map()
    expected = trust_map.get(_trust_key(root, recipe.id))
    return expected == recipe_command_hash(recipe)


def trust_recipe(root: Path, recipe: VerifyRecipe) -> Path:
    """原子记录已审批通过的配方 command 哈希。"""
    path = trusted_recipes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    trust_map = _load_trust_map()
    trust_map[_trust_key(root, recipe.id)] = recipe_command_hash(recipe)
    _atomic_write_json(path, trust_map)
    return path


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def save_verify_recipe(
    root: Path,
    recipe: VerifyRecipe,
    *,
    local: bool = False,
) -> Path:
    """将配方原子写入 .xsgent/verify.json（或 verify.local.json），按 id 更新去重。"""
    fname = LOCAL_RECIPE_FILENAME if local else RECIPE_FILENAME
    target = root.resolve() / ".xsgent" / fname
    existing = _parse_recipe_file(target)
    updated: list[dict[str, Any]] = []
    replaced = False
    for item in existing:
        if item.id == recipe.id:
            updated.append(recipe.to_dict())
            replaced = True
        else:
            updated.append(item.to_dict())
    if not replaced:
        updated.append(recipe.to_dict())
    _atomic_write_json(target, {"version": 1, "recipes": updated})
    return target


def infer_recipe_from_command(
    command: str,
    changed_paths: Sequence[str] = (),
    *,
    recipe_id: str | None = None,
    description: str = "",
) -> VerifyRecipe:
    """从验证命令与改动路径推导一条干净的 VerifyRecipe。"""
    cmd = command.strip()
    dirs: list[str] = []
    for p in changed_paths:
        norm = str(p).replace("\\", "/").lstrip("./")
        if "/" in norm:
            parent = norm.rsplit("/", 1)[0]
            glob = f"{parent}/**"
            if glob not in dirs:
                dirs.append(glob)
    slug_src = recipe_id or re.sub(r"[^a-zA-Z0-9]+", "-", cmd[:40]).strip("-").lower() or "verify"
    return VerifyRecipe(
        id=slug_src,
        command=cmd,
        description=description or f"项目验证配方：{cmd[:60]}",
        paths=tuple(dirs[:5]),
    )


def format_recipes_prompt_hint(recipes: Sequence[VerifyRecipe]) -> str:
    """生成给验证门禁/模型的项目配方提示片段。"""
    if not recipes:
        return ""
    lines = ["已匹配到项目级验证配方（优先使用以下验证命令）："]
    for r in recipes:
        desc = f" — {r.description}" if r.description else ""
        lines.append(f"- [{r.id}]{desc}: `{r.command}`")
    return "\n".join(lines)
