"""内容寻址的上下文原文快照库（L1）。

按 ``prompt_hash`` / ``tools_hash`` 去重原子落盘经脱敏的 system prompt 与工具 Schema，
支持容量裁剪（LRU 按 mtime）以及段落级 Prompt Diff / 工具名级 Tools Diff。
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.context import estimate_tokens
from xsgent.agent.output_filter import redact as base_redact
from xsgent.paths import xsgent_home

SnapshotKind = Literal["prompt", "tools"]

DEFAULT_MAX_FILES = 512
DEFAULT_MAX_BYTES = 32 * 1024 * 1024

_HASH_RE = re.compile(r"^[0-9a-f]{6,64}$")
_SNAPSHOT_FILE_RE = re.compile(r"^(?:prompt|tools)-[0-9a-f]{6,64}\.json$")
_SECTION_SPLIT_RE = re.compile(r"\n\n(?=# )")

_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_RE_SK_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b")
_RE_GITHUB_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})\b"
)
_RE_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")


def validate_snapshot_hash(digest: str) -> str:
    """校验快照哈希格式，仅允许 6–64 位小写十六进制字符以防止路径穿越。"""
    if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
        raise ValueError(f"非法的快照哈希：{digest!r}")
    return digest


def _is_valid_hash(digest: object) -> bool:
    return isinstance(digest, str) and bool(_HASH_RE.fullmatch(digest))


def _digest12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def redact_snapshot_text(text: str) -> str:
    """脱敏快照文本中的常见凭据模式，避免敏感密钥落盘。"""
    if not text:
        return text
    out = _RE_PRIVATE_KEY.sub("<REDACTED:private_key>", text)
    out = _RE_JWT.sub("<REDACTED:jwt>", out)
    out = _RE_SK_KEY.sub("<REDACTED:api_key_sk>", out)
    out = _RE_GITHUB_TOKEN.sub("<REDACTED:github_token>", out)
    out = _RE_AWS_KEY.sub("<REDACTED:aws_key>", out)
    return base_redact(out)


def _redact_json_value(value: Any) -> Any:
    """递归脱敏 JSON 兼容对象中的字符串，保留结构合法性。"""
    if isinstance(value, str):
        return redact_snapshot_text(value)
    if isinstance(value, list):
        return [_redact_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _redact_json_value(v) for k, v in value.items()}
    return value


def split_prompt_sections(system_prompt: str) -> list[dict[str, Any]]:
    """按 ``# 标题`` 切分系统提示词（与 ``stats.prompt_sections`` 保持一致）。"""
    sections: list[dict[str, Any]] = []
    for index, part in enumerate(_SECTION_SPLIT_RE.split(system_prompt)):
        if index == 0:
            title = "base"
        else:
            lines = part.lstrip("# ").splitlines()
            title = lines[0][:40] if lines else ""
        sections.append(
            {
                "title": title,
                "hash": _digest12(part),
                "tokens": estimate_tokens(part),
                "text": part,
            }
        )
    return sections


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _extract_tool_entry(item: Any, index: int) -> tuple[str, Any]:
    """从单条工具定义（OpenAI/Anthropic/通用格式）提取工具名与规范化结构。"""
    if isinstance(item, Mapping):
        fn = item.get("function")
        if isinstance(fn, Mapping) and isinstance(fn.get("name"), str) and fn["name"].strip():
            return fn["name"].strip(), dict(item)
        raw_name = item.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            return raw_name.strip(), dict(item)
    return f"tool_{index}", item


def _normalize_tools_list(parsed: Any) -> list[dict[str, Any]]:
    """把解析后的工具定义列表归一化为 ``[{"name": ..., "schema": ...}]``。"""
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed):
        name, schema = _extract_tool_entry(item, idx)
        out.append({"name": name, "schema": schema})
    return out


def _prompt_section_diff(
    from_doc: Mapping[str, Any],
    to_doc: Mapping[str, Any],
) -> tuple[str | None, list[dict[str, Any]]]:
    """对比两个 prompt 快照的段落差异。"""

    def _load_secs(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw = doc.get("sections")
        if isinstance(raw, list) and raw:
            loaded: list[dict[str, Any]] = []
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                title = str(item.get("title") or "")
                raw_text = item.get("text")
                text = raw_text if isinstance(raw_text, str) else ""
                digest = str(item.get("hash") or (_digest12(text) if text else ""))
                tokens = (
                    int(item["tokens"])
                    if isinstance(item.get("tokens"), int | float)
                    else estimate_tokens(text)
                )
                loaded.append(
                    {"title": title, "hash": digest, "tokens": tokens, "text": text}
                )
            if loaded:
                return loaded
        return split_prompt_sections(str(doc.get("text") or ""))

    def _keyed(
        secs: list[dict[str, Any]],
    ) -> tuple[list[tuple[str, int]], dict[tuple[str, int], dict[str, Any]]]:
        counts: dict[str, int] = {}
        order: list[tuple[str, int]] = []
        mapping: dict[tuple[str, int], dict[str, Any]] = {}
        for sec in secs:
            title = sec["title"]
            occ = counts.get(title, 0)
            counts[title] = occ + 1
            key = (title, occ)
            order.append(key)
            mapping[key] = sec
        return order, mapping

    from_order, from_map = _keyed(_load_secs(from_doc))
    to_order, to_map = _keyed(_load_secs(to_doc))

    changed: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    first_changed: str | None = None

    for key in to_order:
        seen.add(key)
        to_sec = to_map[key]
        from_sec = from_map.get(key)
        if from_sec is None:
            changed.append(
                {
                    "title": to_sec["title"],
                    "status": "added",
                    "from_tokens": None,
                    "to_tokens": to_sec["tokens"],
                }
            )
            if first_changed is None:
                first_changed = to_sec["title"]
        elif from_sec["hash"] != to_sec["hash"] or (
            from_sec["text"] and to_sec["text"] and from_sec["text"] != to_sec["text"]
        ):
            changed.append(
                {
                    "title": to_sec["title"],
                    "status": "modified",
                    "from_tokens": from_sec["tokens"],
                    "to_tokens": to_sec["tokens"],
                }
            )
            if first_changed is None:
                first_changed = to_sec["title"]

    for key in from_order:
        if key in seen:
            continue
        from_sec = from_map[key]
        changed.append(
            {
                "title": from_sec["title"],
                "status": "removed",
                "from_tokens": from_sec["tokens"],
                "to_tokens": None,
            }
        )
        if first_changed is None:
            first_changed = from_sec["title"]

    return first_changed, changed


def _tools_map_from_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    """从 tools 快照文档构造按工具名索引的字典。"""
    raw_tools = doc.get("tools")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_tools, list) and raw_tools:
        for idx, item in enumerate(raw_tools):
            if isinstance(item, Mapping) and "name" in item and "schema" in item:
                entries.append({"name": str(item["name"]), "schema": item["schema"]})
            else:
                name, schema = _extract_tool_entry(item, idx)
                entries.append({"name": name, "schema": schema})
    else:
        raw_json = doc.get("raw_json")
        if isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError:
                parsed = []
            entries = _normalize_tools_list(parsed)

    out: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for entry in entries:
        base_name = entry["name"]
        occ = counts.get(base_name, 0)
        counts[base_name] = occ + 1
        key = base_name if occ == 0 else f"{base_name}#{occ + 1}"
        out[key] = entry["schema"]
    return out


def _bounded_unified_diff(
    from_text: str,
    to_text: str,
    *,
    fromfile: str,
    tofile: str,
    max_diff_lines: int,
) -> tuple[str, bool]:
    lines = list(
        difflib.unified_diff(
            from_text.splitlines(),
            to_text.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            lineterm="",
        )
    )
    limit = max(1, max_diff_lines)
    if len(lines) > limit:
        return "\n".join(lines[:limit]), True
    return "\n".join(lines), False


class ContextSnapshotStore:
    """按哈希去重、原子落盘且带 LRU 容量上限的上下文原文快照库。"""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.base_dir = (
            Path(base_dir)
            if base_dir is not None
            else xsgent_home() / "cache" / "context_snapshots"
        )
        self.max_files = max(1, max_files)
        self.max_bytes = max(1, max_bytes)

    def path_for(self, kind: SnapshotKind, digest: str) -> Path:
        """返回指定类型与哈希的快照文件路径（严格校验哈希防路径穿越）。"""
        if kind not in ("prompt", "tools"):
            raise ValueError(f"非法的快照类型：{kind!r}")
        valid = validate_snapshot_hash(digest)
        return self.base_dir / f"{kind}-{valid}.json"

    def has_snapshot(self, kind: SnapshotKind, digest: str) -> bool:
        """判断本地是否留存指定快照；非法或空哈希返回 False。"""
        if kind not in ("prompt", "tools") or not _is_valid_hash(digest):
            return False
        return (self.base_dir / f"{kind}-{digest}.json").is_file()

    def _write_atomic_dedup(self, target: Path, payload: Mapping[str, Any]) -> Path:
        """写前去重：文件已存在时仅更新 mtime（用于 LRU）而不重写内容。"""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            with contextlib.suppress(OSError):
                os.utime(target, None)
            return target

        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.base_dir,
                prefix=f".{target.stem}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(raw)
                fh.flush()
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
        self._prune()
        return target

    def _prune(self) -> None:
        """按 mtime 从旧到新裁剪超出的快照文件。"""
        if not self.base_dir.is_dir():
            return
        entries: list[tuple[int, str, int, Path]] = []
        total_bytes = 0
        for item in self.base_dir.iterdir():
            if not item.is_file() or not _SNAPSHOT_FILE_RE.fullmatch(item.name):
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            entries.append((st.st_mtime_ns, item.name, st.st_size, item))
            total_bytes += st.st_size

        if len(entries) <= self.max_files and total_bytes <= self.max_bytes:
            return

        entries.sort(key=lambda row: (row[0], row[1]))
        count = len(entries)
        for _, _, size, path in entries:
            if count <= self.max_files and total_bytes <= self.max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            count -= 1
            total_bytes -= size

    def save_prompt(
        self,
        prompt_hash: str,
        system_prompt: str,
        sections: Sequence[Mapping[str, Any]] | None = None,
    ) -> Path:
        """脱敏并按哈希去重保存 system prompt 快照。"""
        target = self.path_for("prompt", prompt_hash)
        if target.is_file():
            with contextlib.suppress(OSError):
                os.utime(target, None)
            return target

        redacted_text = redact_snapshot_text(system_prompt)
        saved_sections: list[dict[str, Any]]
        if sections is not None:
            saved_sections = []
            for sec in sections:
                sec_text = (
                    redact_snapshot_text(str(sec["text"]))
                    if isinstance(sec.get("text"), str)
                    else ""
                )
                title = redact_snapshot_text(str(sec.get("title") or ""))
                sec_hash = str(sec.get("hash") or (_digest12(sec_text) if sec_text else ""))
                sec_tokens = (
                    int(sec["tokens"])
                    if isinstance(sec.get("tokens"), int | float)
                    else estimate_tokens(sec_text)
                )
                saved_sections.append(
                    {
                        "title": title,
                        "hash": sec_hash,
                        "tokens": sec_tokens,
                        **({"text": sec_text} if sec_text else {}),
                    }
                )
        else:
            saved_sections = split_prompt_sections(redacted_text)

        payload: dict[str, Any] = {
            "kind": "prompt",
            "hash": prompt_hash,
            "text": redacted_text,
            "sections": saved_sections,
        }
        return self._write_atomic_dedup(target, payload)

    def save_tools(self, tools_hash: str, tools_json: str) -> Path:
        """脱敏并按哈希去重保存工具 Schema 快照。"""
        target = self.path_for("tools", tools_hash)
        if target.is_file():
            with contextlib.suppress(OSError):
                os.utime(target, None)
            return target

        tools_list: list[dict[str, Any]] = []
        redacted_raw: str
        try:
            parsed = json.loads(tools_json)
        except (json.JSONDecodeError, TypeError):
            redacted_raw = redact_snapshot_text(tools_json)
        else:
            redacted_obj = _redact_json_value(parsed)
            tools_list = _normalize_tools_list(redacted_obj)
            redacted_raw = _canonical_json(redacted_obj)

        payload: dict[str, Any] = {
            "kind": "tools",
            "hash": tools_hash,
            "raw_json": redacted_raw,
            "tools": tools_list,
        }
        return self._write_atomic_dedup(target, payload)

    def _load(self, kind: SnapshotKind, digest: str) -> dict[str, Any] | None:
        if kind not in ("prompt", "tools") or not _is_valid_hash(digest):
            return None
        path = self.base_dir / f"{kind}-{digest}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def load_prompt(self, prompt_hash: str) -> dict[str, Any] | None:
        """读取指定哈希的 prompt 快照，缺失或损坏返回 None。"""
        return self._load("prompt", prompt_hash)

    def load_tools(self, tools_hash: str) -> dict[str, Any] | None:
        """读取指定哈希的 tools 快照，缺失或损坏返回 None。"""
        return self._load("tools", tools_hash)

    def diff_snapshots(
        self,
        kind: SnapshotKind,
        from_hash: str,
        to_hash: str,
        *,
        max_diff_lines: int = 240,
    ) -> dict[str, Any]:
        """对比两份上下文原文快照，输出结构化摘要与截断安全的 unified diff。"""
        if kind not in ("prompt", "tools"):
            raise ValueError(f"非法的快照类型：{kind!r}")
        valid_from = validate_snapshot_hash(from_hash)
        valid_to = validate_snapshot_hash(to_hash)

        from_doc = self._load(kind, valid_from)
        to_doc = self._load(kind, valid_to)
        missing: list[str] = []
        if from_doc is None:
            missing.append(valid_from)
        if to_doc is None:
            missing.append(valid_to)

        if missing or from_doc is None or to_doc is None:
            base: dict[str, Any] = {
                "kind": kind,
                "from_hash": valid_from,
                "to_hash": valid_to,
                "available": False,
                "missing": missing,
                "unified_diff": "",
                "truncated": False,
            }
            if kind == "prompt":
                base["first_changed_section"] = None
                base["changed_sections"] = []
            else:
                base["added_tools"] = []
                base["removed_tools"] = []
                base["modified_tools"] = []
            return base

        if kind == "prompt":
            first_changed, changed_sections = _prompt_section_diff(from_doc, to_doc)
            diff_text, truncated = _bounded_unified_diff(
                str(from_doc.get("text") or ""),
                str(to_doc.get("text") or ""),
                fromfile=f"prompt-{valid_from}",
                tofile=f"prompt-{valid_to}",
                max_diff_lines=max_diff_lines,
            )
            return {
                "kind": "prompt",
                "from_hash": valid_from,
                "to_hash": valid_to,
                "available": True,
                "missing": [],
                "first_changed_section": first_changed,
                "changed_sections": changed_sections,
                "unified_diff": diff_text,
                "truncated": truncated,
            }

        from_map = _tools_map_from_doc(from_doc)
        to_map = _tools_map_from_doc(to_doc)
        from_names = set(from_map)
        to_names = set(to_map)
        added_tools = sorted(to_names - from_names)
        removed_tools = sorted(from_names - to_names)
        modified_tools = sorted(
            name
            for name in (from_names & to_names)
            if _canonical_json(from_map[name]) != _canonical_json(to_map[name])
        )
        from_canon = _canonical_json(from_map) if from_map else str(from_doc.get("raw_json") or "")
        to_canon = _canonical_json(to_map) if to_map else str(to_doc.get("raw_json") or "")
        diff_text, truncated = _bounded_unified_diff(
            from_canon,
            to_canon,
            fromfile=f"tools-{valid_from}",
            tofile=f"tools-{valid_to}",
            max_diff_lines=max_diff_lines,
        )
        return {
            "kind": "tools",
            "from_hash": valid_from,
            "to_hash": valid_to,
            "available": True,
            "missing": [],
            "added_tools": added_tools,
            "removed_tools": removed_tools,
            "modified_tools": modified_tools,
            "unified_diff": diff_text,
            "truncated": truncated,
        }


def default_context_snapshot_store() -> ContextSnapshotStore:
    """按当前 ``xsgent_home()`` 构造默认快照库（便于测试 monkeypatch 环境变量）。"""
    return ContextSnapshotStore()
