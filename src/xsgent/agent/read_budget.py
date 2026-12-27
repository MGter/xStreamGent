"""设计 0030 §4 P0-3：可续读的内容预算与连续分页（L1 纯函数）。

页预算包含行号与续读提示；先对未指定范围的长文件试验 10000 字符软预算，显式范围同理。
长行按列偏移续读，不丢字；版本变化由调用方拒绝拼接。仅在有可用符号解析器时返回大纲，
Markdown 优先章节目录，解析器缺失回退普通分页。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from xsgent.agent.context import estimate_tokens

READ_BUDGET_SOFT_CHARS = 10_000
MAX_LINE_CHARS = 2000
PAGE_SUFFIX_RESERVE = 180
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class ReadPage:
    """一页读取结果与续读元数据。"""

    text: str
    range_start: int
    range_end: int
    next_line: int | None
    next_column: int | None
    total_lines: int
    truncated: bool
    column_offset: int
    soft_limited: bool
    version: str
    continuation_ref: str | None
    outline: str = ""
    partial: bool = False
    delivered_chars: int = 0
    sent_tokens_est: int = 0


def paginate_read(
    lines: list[str],
    *,
    offset: int = 1,
    limit: int = 2000,
    column: int = 1,
    soft_chars: int = READ_BUDGET_SOFT_CHARS,
    max_line_chars: int = MAX_LINE_CHARS,
    hard_chars: int = 40_000,
    hard_tokens: int = 8000,
    version: str = "",
) -> ReadPage:
    """按行号/列偏移分页：软预算含行号与续读提示，长行可列续读。"""
    total = len(lines)
    if total == 0:
        return ReadPage(
            text="（空文件）",
            range_start=0,
            range_end=0,
            next_line=None,
            next_column=None,
            total_lines=0,
            truncated=False,
            column_offset=column,
            soft_limited=False,
            version=version,
            continuation_ref=None,
            partial=False,
        )
    start = max(1, offset)
    start_col = max(1, column)
    budget_chars = max(200, min(int(soft_chars), int(hard_chars)))
    max_content_chars = max(80, budget_chars - PAGE_SUFFIX_RESERVE)
    rendered: list[str] = []
    used_chars = 0
    used_tokens = 0
    end = start - 1
    next_line: int | None = None
    next_column: int | None = None
    for number in range(start, min(total, start - 1 + limit) + 1):
        raw = lines[number - 1]
        col = start_col if number == start else 1
        slice_text = raw[col - 1 :] if col > 1 else raw
        line_cut = len(slice_text) > max_line_chars
        shown = slice_text[:max_line_chars]
        marker = ""
        if line_cut:
            end_col = col + len(shown) - 1
            marker = (
                f"…[本行共 {len(raw)} 字符，本页显示第 {col}-{end_col} 列，"
                f"续读 column={end_col + 1}]"
            )
        rendered_line = f"{number:>6}\t{shown}{marker}"
        line_tokens = estimate_tokens(shown)
        candidate_chars = used_chars + len(rendered_line) + (1 if rendered else 0)
        if rendered and (
            candidate_chars > max_content_chars or used_tokens + line_tokens > hard_tokens
        ):
            break
        rendered.append(rendered_line)
        used_chars = candidate_chars
        used_tokens += line_tokens
        end = number
        if line_cut:
            next_line = number
            next_column = col + len(shown)
            break
    if end < start:
        end = start
    if next_line is None and end < total:
        next_line, next_column = end + 1, 1
    body = "\n".join(rendered)
    continuation_ref: str | None = None
    if next_line is not None:
        cont_col = next_column or 1
        continuation_ref = f"offset={next_line}" + (
            f"&column={cont_col}" if cont_col > 1 else ""
        )
        body += (
            f"\n...[文件共 {total} 行，本次显示第 {start}-{end} 行；版本 {version}；"
            f"继续读取请传 offset={next_line} column={cont_col}]"
        )
    truncated = next_line is not None
    if len(body) > hard_chars:
        body = body[:hard_chars] + f"\n...[输出过长，已截断；原始长度 {len(body)} 字符]"
    return ReadPage(
        text=body,
        range_start=start,
        range_end=max(end, start),
        next_line=next_line,
        next_column=next_column if next_line is not None else None,
        total_lines=total,
        truncated=truncated,
        column_offset=start_col,
        soft_limited=truncated,
        version=version,
        continuation_ref=continuation_ref,
        partial=truncated or start > 1 or start_col > 1,
        delivered_chars=len(body),
        sent_tokens_est=estimate_tokens(body),
    )


def outline_for(path: Path, text: str, *, max_chars: int = 600) -> str:
    """有无可用解析器时返回大纲/章节摘要；否则返回空串（回退普通分页）。"""
    suffix = path.suffix.lower()
    if suffix in (".md", ".markdown"):
        lines = text.splitlines()
        headings: list[str] = []
        for idx, line in enumerate(lines, 1):
            match = _MD_HEADING_RE.match(line)
            if not match:
                continue
            level = len(match.group(1))
            title = match.group(2).strip()
            headings.append(f"L{level} {title} [L{idx}]")
            if len(headings) >= 20:
                break
        if not headings:
            return ""
        summary = "[大纲·Markdown 章节] " + " / ".join(headings)
        return summary[:max_chars]
    try:
        from xsgent.agent.symbols.languages import language_for, parse_file

        language = language_for(path)
        if language is None or not language.available():
            return ""
        result = parse_file(path)
    except Exception:
        return ""
    rows: list[str] = []
    try:
        for symbol, _depth in result.walk():
            span = symbol.start if symbol.decl or symbol.start == symbol.end else (
                f"{symbol.start}-{symbol.end}"
            )
            rows.append(f"{symbol.kind} {symbol.name} [{span}]")
            if len(rows) >= 12:
                break
    except Exception:
        return ""
    if not rows:
        return ""
    return ("[大纲] " + " / ".join(rows))[:max_chars]
