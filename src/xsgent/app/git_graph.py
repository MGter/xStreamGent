"""结构化 git 提交历史与 DAG 泳道布局（TUI 与 Web 共用）。

不依赖 ``git log --graph`` 的纯文本字符画，而是读取每个提交的 ``parents`` 与完整引用名，
计算无空行的泳道坐标、颜色索引与边连接：

- TUI 端用 Unicode 箱线符号与多色泳道渲染（每条提交严格占一行）。
- Web 端用 SVG 贝塞尔曲线绘制泳道节点与连线，并渲染胶囊 ref 标签。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

GitLogScope = Literal["clean", "head", "all"]

DEFAULT_LOG_LIMIT = 100
MAX_LOG_LIMIT = 500
PALETTE_SIZE = 8

_SCOPE_ORDER: tuple[GitLogScope, ...] = ("clean", "head", "all")
_SCOPE_LABELS: dict[GitLogScope, str] = {
    "clean": "业务分支",
    "head": "当前分支",
    "all": "全部（含快照）",
}

_FORMAT = "%H%x1f%h%x1f%P%x1f%D%x1f%an%x1f%ct%x1f%s%x00"


def normalize_scope(value: str | None) -> GitLogScope:
    """规范化提交历史筛选范围，未知值退回默认的 ``clean``。"""
    if value in ("clean", "head", "all"):
        return value
    return "clean"


def next_scope(current: GitLogScope) -> GitLogScope:
    """在 ``业务分支 → 当前分支 → 全部（含快照）`` 之间循环切换。"""
    idx = _SCOPE_ORDER.index(current)
    return _SCOPE_ORDER[(idx + 1) % len(_SCOPE_ORDER)]


def scope_label(scope: GitLogScope) -> str:
    return _SCOPE_LABELS[scope]


def log_command(
    *,
    scope: GitLogScope = "clean",
    limit: int = DEFAULT_LOG_LIMIT,
) -> tuple[str, ...]:
    """构造带结构化格式与引用筛选的 ``git log`` 参数。

    多取 1 条用于准确判断 ``has_more``（是否存在更早提交）。
    """
    capped = max(1, min(int(limit), MAX_LOG_LIMIT))
    args: list[str] = [
        "log",
        "--topo-order",
        "--no-color",
        "--decorate=full",
        f"-n{capped + 1}",
        f"--format={_FORMAT}",
    ]
    if scope == "all":
        args.extend(["--decorate-refs=HEAD", "--decorate-refs=refs/", "--all"])
    elif scope == "head":
        args.append("HEAD")
    else:
        # 业务分支：排除 xsgent 内部快照、子代理与 worktree 临时分支；显式包含 HEAD
        args.extend(
            [
                "--decorate-refs-exclude=refs/heads/xsgent/*",
                "--decorate-refs-exclude=refs/heads/worktree-agent-*",
                "--exclude=xsgent/*",
                "--exclude=worktree-agent-*",
                "--branches",
                "--remotes",
                "--tags",
                "HEAD",
            ]
        )
    return tuple(args)


@dataclass(frozen=True)
class GitRef:
    """提交上挂的一个引用（已分类并做紧凑命名）。"""

    kind: Literal["head", "branch", "remote", "tag", "checkpoint", "stash", "other"]
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "name": self.name}


@dataclass(frozen=True)
class RawCommit:
    full_hash: str
    sha: str
    parents: tuple[str, ...]
    refs: tuple[GitRef, ...]
    author: str
    timestamp: int
    subject: str


@dataclass(frozen=True)
class GraphRow:
    """带泳道几何信息的单条提交。"""

    sha: str
    refs: tuple[GitRef, ...]
    author: str
    timestamp: int
    subject: str
    is_merge: bool
    col: int
    color: int
    rails: tuple[tuple[int, int], ...]  # (lane, color)：贯穿本行上下、不经过当前节点
    incoming: tuple[tuple[int, int], ...]  # (from_lane, color)：从上边界连向 (col, mid)
    outgoing: tuple[tuple[int, int], ...]  # (to_lane, color)：从 (col, mid) 连向下边界
    width: int  # 本行涉及的最大列号 + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "refs": [ref.to_dict() for ref in self.refs],
            "author": self.author,
            "timestamp": self.timestamp,
            "subject": self.subject,
            "isMerge": self.is_merge,
            "col": self.col,
            "color": self.color,
            "rails": [[lane, color] for lane, color in self.rails],
            "incoming": [[lane, color] for lane, color in self.incoming],
            "outgoing": [[lane, color] for lane, color in self.outgoing],
            "width": self.width,
        }


@dataclass(frozen=True)
class GitLogPage:
    scope: GitLogScope
    rows: tuple[GraphRow, ...]
    max_width: int
    has_more: bool
    limit: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "rows": [row.to_dict() for row in self.rows],
            "maxWidth": self.max_width,
            "hasMore": self.has_more,
            "limit": self.limit,
        }


def _short_ref_name(full: str) -> GitRef | None:
    item = full.strip()
    if not item:
        return None
    if item == "HEAD":
        return GitRef("head", "HEAD")
    if item.startswith("HEAD -> "):
        target = item[len("HEAD -> ") :].strip()
        if target.startswith("refs/heads/"):
            target = target[len("refs/heads/") :]
        return GitRef("head", target or "HEAD")
    if " -> " in item:
        # 例如 refs/remotes/origin/HEAD -> refs/remotes/origin/master，冗余指向直接略过
        return None
    if item.startswith("tag: "):
        tag = item[len("tag: ") :].strip()
        if tag.startswith("refs/tags/"):
            tag = tag[len("refs/tags/") :]
        return GitRef("tag", tag)
    if item.startswith("refs/heads/"):
        return GitRef("branch", item[len("refs/heads/") :])
    if item.startswith("refs/remotes/"):
        return GitRef("remote", item[len("refs/remotes/") :])
    if item.startswith("refs/tags/"):
        return GitRef("tag", item[len("refs/tags/") :])
    if item.startswith("refs/xsgent/checkpoints/"):
        rest = item[len("refs/xsgent/checkpoints/") :]
        parts = rest.split("/")
        if len(parts) >= 2:
            sess, seq = parts[-2], parts[-1]
            short_sess = sess[-6:] if len(sess) > 6 else sess
            return GitRef("checkpoint", f"cp:{short_sess}#{seq}")
        return GitRef("checkpoint", f"cp:{rest}")
    if item == "refs/stash":
        return GitRef("stash", "stash")
    if item.startswith("refs/"):
        return GitRef("other", item[len("refs/") :])
    return GitRef("other", item)


def _is_internal_branch(name: str) -> bool:
    return name.startswith("xsgent/") or name.startswith("worktree-agent-")


def _parse_refs(raw: str, *, include_internal: bool = True) -> tuple[GitRef, ...]:
    refs: list[GitRef] = []
    seen: set[tuple[str, str]] = set()
    for part in raw.split(","):
        parsed = _short_ref_name(part)
        if parsed is None:
            continue
        if not include_internal:
            if parsed.kind == "checkpoint":
                continue
            if parsed.kind == "branch" and _is_internal_branch(parsed.name):
                continue
        key = (parsed.kind, parsed.name)
        if key not in seen:
            seen.add(key)
            refs.append(parsed)
    # 稳定排序：HEAD → 本地分支 → tag → 远程 → stash → 其他 → checkpoint
    order = {
        "head": 0,
        "branch": 1,
        "tag": 2,
        "remote": 3,
        "stash": 4,
        "other": 5,
        "checkpoint": 6,
    }
    refs.sort(key=lambda r: order.get(r.kind, 9))
    return tuple(refs)


def parse_commits(raw: bytes, *, include_internal_refs: bool = True) -> list[RawCommit]:
    """解析 ``log_command`` 输出的 NUL 分隔记录。"""
    commits: list[RawCommit] = []
    text = raw.decode("utf-8", "replace")
    for record in text.split("\x00"):
        record = record.lstrip("\r\n")
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 7:
            continue
        full_hash, sha, parents_raw, refs_raw, author, ts_raw, subject = (
            parts[0],
            parts[1],
            parts[2],
            parts[3],
            parts[4],
            parts[5],
            "\x1f".join(parts[6:]).strip("\r\n"),
        )
        if not full_hash:
            continue
        parents = tuple(p for p in parents_raw.split() if p)
        try:
            timestamp = int(ts_raw)
        except ValueError:
            timestamp = 0
        commits.append(
            RawCommit(
                full_hash=full_hash,
                sha=sha or full_hash[:7],
                parents=parents,
                refs=_parse_refs(refs_raw, include_internal=include_internal_refs),
                author=author,
                timestamp=timestamp,
                subject=subject,
            )
        )
    return commits


def _first_free_slot(lanes: list[str | None]) -> int:
    for idx, value in enumerate(lanes):
        if value is None:
            return idx
    lanes.append(None)
    return len(lanes) - 1


def _trim_lanes(lanes: list[str | None], colors: list[int]) -> None:
    while lanes and lanes[-1] is None:
        lanes.pop()
        colors.pop()


def _ensure_color_len(lanes: list[str | None], colors: list[int], default_color: int) -> None:
    while len(colors) < len(lanes):
        colors.append(default_color)


def layout_commits(commits: list[RawCommit]) -> tuple[list[GraphRow], int]:
    """为按拓扑序排列的提交分配泳道列与颜色，返回 ``(rows, max_width)``。"""
    lanes: list[str | None] = []
    lane_colors: list[int] = []
    next_color = 0

    def take_color() -> int:
        nonlocal next_color
        color = next_color % PALETTE_SIZE
        next_color += 1
        return color

    rows: list[GraphRow] = []
    max_width = 1

    for commit in commits:
        matching = [idx for idx, target in enumerate(lanes) if target == commit.full_hash]
        incoming: list[tuple[int, int]] = []
        if matching:
            col = matching[0]
            color = lane_colors[col]
            for idx in matching:
                incoming.append((idx, lane_colors[idx]))
            for idx in matching[1:]:
                lanes[idx] = None
        else:
            col = _first_free_slot(lanes)
            color = take_color()
            _ensure_color_len(lanes, lane_colors, color)
            lane_colors[col] = color

        # 贯穿本行上下、不与当前节点相交的泳道
        rails: list[tuple[int, int]] = []
        for idx, target in enumerate(lanes):
            if target is not None and idx != col:
                rails.append((idx, lane_colors[idx]))

        # 计算从当前节点向下延伸到各父提交的出边
        outgoing: list[tuple[int, int]] = []
        seen_parents: set[str] = set()
        unique_parents = [
            p for p in commit.parents if not (p in seen_parents or seen_parents.add(p))
        ]

        if not unique_parents:
            lanes[col] = None
        else:
            first_parent = unique_parents[0]
            existing = next(
                (idx for idx, target in enumerate(lanes) if idx != col and target == first_parent),
                None,
            )
            if existing is not None and existing < col:
                # 当前支线位于右侧：向右合并回左侧已有主干泳道，释放本列
                outgoing.append((existing, color))
                lanes[col] = None
            else:
                # 主干始终锚定在最左侧列；若右侧已有同父提交泳道，留待父提交行自然汇入
                lanes[col] = first_parent
                lane_colors[col] = color
                outgoing.append((col, color))

            for parent in unique_parents[1:]:
                existing = next(
                    (idx for idx, target in enumerate(lanes) if target == parent),
                    None,
                )
                if existing is not None:
                    outgoing.append((existing, lane_colors[existing]))
                else:
                    new_col = _first_free_slot(lanes)
                    new_color = take_color()
                    _ensure_color_len(lanes, lane_colors, new_color)
                    lanes[new_col] = parent
                    lane_colors[new_col] = new_color
                    outgoing.append((new_col, new_color))

        used_cols = [
            col,
            *(c for c, _ in rails),
            *(c for c, _ in incoming),
            *(c for c, _ in outgoing),
        ]
        width = max(used_cols) + 1 if used_cols else 1
        max_width = max(max_width, width)

        _trim_lanes(lanes, lane_colors)

        rows.append(
            GraphRow(
                sha=commit.sha,
                refs=commit.refs,
                author=commit.author,
                timestamp=commit.timestamp,
                subject=commit.subject,
                is_merge=len(unique_parents) > 1,
                col=col,
                color=color,
                rails=tuple(rails),
                incoming=tuple(incoming),
                outgoing=tuple(outgoing),
                width=width,
            )
        )

    return rows, max_width


def build_log_page(
    raw: bytes,
    *,
    scope: GitLogScope = "clean",
    limit: int = DEFAULT_LOG_LIMIT,
) -> GitLogPage:
    """解析 ``git log`` 输出并生成分页后的结构化 DAG 视图。"""
    capped = max(1, min(int(limit), MAX_LOG_LIMIT))
    commits = parse_commits(raw, include_internal_refs=(scope == "all"))
    has_more = len(commits) > capped
    if has_more:
        commits = commits[:capped]
    rows, max_width = layout_commits(commits)
    return GitLogPage(
        scope=scope,
        rows=tuple(rows),
        max_width=max_width if rows else 0,
        has_more=has_more,
        limit=capped,
    )


def format_relative_time(timestamp: int, now: float | None = None) -> str:
    """紧凑中文相对时间：``刚刚 / 10m / 3h / 4d / 12-20 / 2024-12-20``。"""
    if timestamp <= 0:
        return ""
    current = datetime.now().timestamp() if now is None else now
    passed = max(0.0, current - timestamp)
    if passed < 60:
        return "刚刚"
    if passed < 3600:
        return f"{int(passed // 60)}m"
    if passed < 86400:
        return f"{int(passed // 3600)}h"
    if passed < 7 * 86400:
        return f"{int(passed // 86400)}d"
    dt = datetime.fromtimestamp(timestamp)
    now_dt = datetime.fromtimestamp(current)
    day = f"{dt.month:02d}-{dt.day:02d}"
    return day if dt.year == now_dt.year else f"{dt.year}-{day}"


# ---- TUI 单行 Unicode 箱线绘制 ----------------------------------------------------

_UP, _DOWN, _LEFT, _RIGHT = 1, 2, 4, 8
_BOX_GLYPHS: dict[int, str] = {
    0: " ",
    _UP: "│",
    _DOWN: "│",
    _UP | _DOWN: "│",
    _LEFT: "─",
    _RIGHT: "─",
    _LEFT | _RIGHT: "─",
    _DOWN | _RIGHT: "╭",
    _DOWN | _LEFT: "╮",
    _UP | _RIGHT: "╰",
    _UP | _LEFT: "╯",
    _UP | _DOWN | _RIGHT: "├",
    _UP | _DOWN | _LEFT: "┤",
    _DOWN | _LEFT | _RIGHT: "┬",
    _UP | _LEFT | _RIGHT: "┴",
    _UP | _DOWN | _LEFT | _RIGHT: "┼",
}


def render_unicode_graph(row: GraphRow, *, pad_lanes: int = 0) -> list[tuple[str, int]]:
    """把单行 ``GraphRow`` 渲染成带颜色索引的 Unicode 字符片段 ``[(text, color_idx), ...]``。

    ``color_idx == -1`` 表示空白填充。每条提交严格占一行，不产生 ``|/`` 等过渡空行。
    """
    lanes = max(row.width, pad_lanes, 1)
    cell_count = lanes * 2
    masks = [0] * cell_count
    colors = [-1] * cell_count

    def paint(pos: int, bits: int, color: int, *, prefer: bool = False) -> None:
        if 0 <= pos < cell_count:
            masks[pos] |= bits
            if prefer or colors[pos] == -1:
                colors[pos] = color

    # 先画贯穿本行的垂直泳道，确保交叉点优先保持垂直主线的颜色
    for lane, r_color in row.rails:
        paint(lane * 2, _UP | _DOWN, r_color, prefer=True)

    # 再画入边与出边
    for from_lane, f_color in row.incoming:
        if from_lane == row.col:
            paint(from_lane * 2, _UP, f_color)
        elif from_lane > row.col:
            paint(from_lane * 2, _UP | _LEFT, f_color)
            for pos in range(row.col * 2 + 1, from_lane * 2):
                paint(pos, _LEFT | _RIGHT, f_color)
            paint(row.col * 2, _RIGHT, f_color)
        else:
            paint(from_lane * 2, _UP | _RIGHT, f_color)
            for pos in range(from_lane * 2 + 1, row.col * 2):
                paint(pos, _LEFT | _RIGHT, f_color)
            paint(row.col * 2, _LEFT, f_color)

    for to_lane, t_color in row.outgoing:
        if to_lane == row.col:
            paint(to_lane * 2, _DOWN, t_color)
        elif to_lane > row.col:
            paint(to_lane * 2, _DOWN | _LEFT, t_color)
            for pos in range(row.col * 2 + 1, to_lane * 2):
                paint(pos, _LEFT | _RIGHT, t_color)
            paint(row.col * 2, _RIGHT, t_color)
        else:
            paint(to_lane * 2, _DOWN | _RIGHT, t_color)
            for pos in range(to_lane * 2 + 1, row.col * 2):
                paint(pos, _LEFT | _RIGHT, t_color)
            paint(row.col * 2, _LEFT, t_color)

    has_head = any(ref.kind == "head" for ref in row.refs)
    node_glyph = "◎" if has_head else ("◆" if row.is_merge else "●")
    node_pos = row.col * 2

    # 合并相邻同色字符，减少 Text.append 次数
    segments: list[tuple[str, int]] = []
    for pos in range(cell_count):
        if pos == node_pos:
            ch, ch_color = node_glyph, row.color
        else:
            ch = _BOX_GLYPHS.get(masks[pos], " ")
            ch_color = colors[pos] if ch != " " else -1
        if segments and segments[-1][1] == ch_color:
            segments[-1] = (segments[-1][0] + ch, ch_color)
        else:
            segments.append((ch, ch_color))
    return segments
