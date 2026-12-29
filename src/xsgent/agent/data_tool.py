"""只读分析小型 UTF-8 数据文件。"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from xsgent.agent.calc_tool import percentile
from xsgent.agent.tools import READ_OUTPUT_CHARS, Tool, ToolContext, ToolError, ToolRegistry
from xsgent.winconsole import hidden_window_kwargs

MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 50000
REGEX_SECONDS = 2
Row = dict[str, Any]
Scalar = str | int | float | bool | None


class DataAnalyzeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    format: Literal["jsonl", "csv", "text"] = "jsonl"
    extract_regex: str | None = Field(
        None,
        min_length=1,
        max_length=512,
        description="仅 text，逐行搜索 Python 命名组 (?P<字段>...)，跳过未匹配行；默认字段 line",
    )
    filters: dict[str, Scalar | list[Scalar]] = Field(
        default_factory=dict,
        max_length=32,
        description="字段等值筛选，列表表示任选，多个字段须同时满足。CSV 和正则字段为字符串",
    )
    group_by: str | list[str] = Field(default_factory=list)
    deduplicate_by: str | list[str] = Field(
        default_factory=list, description="筛选后全局按键保留首条，再分组"
    )
    include_duplicates: bool = Field(False, description="额外列出重复键和出现次数")
    aggregate: dict[str, str | list[str]] = Field(
        default_factory=dict,
        max_length=32,
        description='字段到操作，如 {"ms":["mean","p95"],"time":["min","max"]}；忽略空值',
    )
    limit: int = Field(100, ge=1, le=500, description="分组及重复键各自最多展示条数")


# 标准库 re 在回溯期间可能一直持有 GIL。子进程只接收数据，固定程序不拼接用户输入。
_REGEX_PROGRAM = r"""
import json, re, sys
if sys.platform.startswith('linux'):
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = 256 * 1024 * 1024
    if soft == resource.RLIM_INFINITY or soft > cap:
        resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
pattern, text, limit, budget = json.loads(sys.stdin.buffer.read())
try:
    rx = re.compile(pattern)
    if not 1 <= len(rx.groupindex) <= 32:
        raise ValueError('需要 1 到 32 个命名组')
    rows = []
    for line in text.split('\n'):
        if not line:
            continue
        match = rx.search(line.removesuffix('\r'))
        if match:
            row = match.groupdict()
            budget -= sum(len(k) + len(v or '') for k,v in row.items())
            if len(rows) >= limit or budget < 0:
                raise ValueError('提取结果过大')
            rows.append(row)
    print(json.dumps(rows))
except (re.error, ValueError, OverflowError, RecursionError) as exc:
    print(json.dumps(str(exc)))
"""


def run_regex_helper() -> int:
    """冻结态复用开发态的固定标准库脚本，用户数据只从 stdin 读取。"""
    exec(_REGEX_PROGRAM, {})
    return 0


def _rows(text: str, args: DataAnalyzeArgs) -> Iterator[Row]:
    if args.extract_regex:
        if args.format != "text":
            raise ToolError("extract_regex 仅支持 text")
        argv = (
            [sys.executable, "--regex-helper"]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-I", "-S", "-c", _REGEX_PROGRAM]
        )
        from xsgent.agent.process_environment import build_target_env

        try:
            result = subprocess.run(
                argv,
                env=build_target_env(profile="model_exec", strict_home=True).env,
                input=json.dumps(
                    [args.extract_regex, text, MAX_ROWS, MAX_BYTES], ensure_ascii=False
                ).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=REGEX_SECONDS,
                check=True,
                **hidden_window_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError("正则匹配超时") from exc
        except subprocess.CalledProcessError as exc:
            raise ToolError("正则提取失败") from exc
        data = json.loads(result.stdout)
        if isinstance(data, str):
            raise ToolError(f"正则错误：{data}")
        yield from data
        return
    stream = io.StringIO(text, newline="")
    if args.format == "csv":
        reader = csv.DictReader(stream, strict=True)
        names = reader.fieldnames or []
        if not names or len(names) > 256 or len(set(names)) != len(names) or "" in names:
            raise ToolError("CSV 需要唯一非空表头，最多 256 列")
        for row in reader:
            if None in row or None in row.values():
                raise ToolError(f"CSV 第 {reader.line_num} 行列数不一致")
            yield row
        return
    for i, line in enumerate(stream, 1):
        if not line.strip():
            continue
        if args.format == "text":
            yield {"line": line.rstrip("\r\n")}
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise ToolError(f"JSONL 第 {i} 行解析失败") from exc
        if not isinstance(item, dict):
            raise ToolError(f"JSONL 第 {i} 行需要对象")
        yield item


def _number(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("需要数值")
    number = (
        int(value)
        if isinstance(value, str) and value.lstrip("+-").isdecimal()
        else float(value)
        if isinstance(value, str)
        else value
    )
    if not math.isfinite(number):
        raise ValueError("需要有限数值")
    return number


def _stats(rows: list[Row], field: str, ops: list[str]) -> Row:
    values = [r[field] for r in rows if r.get(field) not in (None, "")]
    if ops == ["count"]:
        return {"count": len(values)}
    result: Row = {}
    try:
        numbers = [_number(v) for v in values]
    except ValueError as exc:
        if not all(isinstance(v, str) for v in values) or set(ops) - {"count", "min", "max"}:
            raise ToolError(f"{field} 需要有限数值") from exc
        numbers = []
    for op in ops:
        if op == "count":
            result[op] = len(values)
        elif not values:
            result[op] = None
        elif op in ("min", "max"):
            choose = min if op == "min" else max
            if numbers:
                result[op] = choose(numbers)
            else:
                try:
                    result[op] = choose(values, key=datetime.fromisoformat)
                except ValueError:
                    result[op] = choose(values)
        elif op == "sum":
            result[op] = sum(numbers)
        elif op in ("avg", "mean"):
            result[op] = sum(numbers) / len(numbers)
        else:
            result[op] = percentile(numbers, 50 if op == "median" else int(op[1:]))
    return result


def _fields(value: str | list[str]) -> list[str]:
    fields = [value] if isinstance(value, str) else value
    if len(fields) > 32 or len(set(fields)) != len(fields) or "" in fields:
        raise ToolError("最多指定 32 个不同的非空字段或操作")
    return fields


def _key(row: Row, fields: list[str]) -> tuple[Any, ...]:
    for field in fields:
        if field not in row or isinstance(row[field], dict | list):
            raise ToolError(f"缺少键字段或字段不是标量：{field}")
    return tuple(row[f] for f in fields)


def _analyze(args: DataAnalyzeArgs, context: ToolContext) -> str:
    path = context.resolve_path(args.path)
    if not path.is_file():
        raise ToolError("文件不存在或不是普通文件")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ToolError(f"文件过大，上限 {MAX_BYTES} 字节")
    text = raw.decode("utf-8-sig")
    group, dedup = _fields(args.group_by), _fields(args.deduplicate_by)
    ops = {k: _fields(v) for k, v in args.aggregate.items()}
    allowed = {"count", "min", "max", "sum", "mean", "avg", "median"} | {
        f"p{i}" for i in range(101)
    }
    if sum(map(len, ops.values())) > 64 or any(not v or set(v) - allowed for v in ops.values()):
        raise ToolError("聚合操作不支持或超过 64 项")
    filters = {k: set(v if isinstance(v, list) else [v]) for k, v in args.filters.items()}
    groups: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
    if not group:
        groups[()] = []
    seen: Counter[tuple[Any, ...]] = Counter()
    total = matched = count = cells = 0
    for row in _rows(text, args):
        total += 1
        cells += len(row)
        if total > MAX_ROWS or cells > 500000:
            raise ToolError("记录超过 50000 行或 500000 个字段")
        if any(k not in row or row[k] not in choices for k, choices in filters.items()):
            continue
        matched += 1
        if dedup:
            key = _key(row, dedup)
            seen[key] += 1
            if seen[key] > 1:
                continue
        groups[_key(row, group)].append(row)
        count += 1
    output: Row = {
        "total": total,
        "matched": matched,
        "count": count,
        "duplicate_count": matched - count,
        "group_count": len(groups),
        "groups": [],
        "truncated": False,
    }
    if args.include_duplicates:
        output["duplicates"] = []
    budget = READ_OUTPUT_CHARS - 512

    def append(name: str, item: Row) -> bool:
        nonlocal budget
        size = len(json.dumps(item, ensure_ascii=False, allow_nan=False)) + 2
        if size > budget or len(output[name]) >= args.limit:
            output["truncated"] = True
            return False
        budget -= size
        output[name].append(item)
        return True

    for key, rows in groups.items():
        stats = {f: _stats(rows, f, actions) for f, actions in ops.items()}
        if not append(
            "groups",
            {"key": dict(zip(group, key, strict=True)), "count": len(rows), "aggregate": stats},
        ):
            break
    if args.include_duplicates:
        for key, n in seen.items():
            if n > 1 and not append(
                "duplicates", {"key": dict(zip(dedup, key, strict=True)), "count": n}
            ):
                break
    # JSONL 转义序列可能包含孤立代理码，避免把非法 UTF-8 传给下游。
    result = json.dumps(output, ensure_ascii=False, allow_nan=False)
    result.encode("utf-8")
    return result


async def _data_analyze(args: DataAnalyzeArgs, context: ToolContext) -> str:
    try:
        return await asyncio.to_thread(_analyze, args, context)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, csv.Error) as exc:
        raise ToolError(f"数据分析失败：{str(exc)[:200]}") from exc


def register_data_tool(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="data_analyze",
            args_model=DataAnalyzeArgs,
            handler=_data_analyze,
            read_only=True,
            description=(
                "只读分析工作区 UTF-8 JSONL、CSV 或文本（最多 4 MiB、50000 条）。"
                "按提取、筛选、去重、分组顺序返回 JSON，groups 内含 key、count、aggregate。"
                "支持 count/sum/avg/mean/median/p0 到 p100/min/max，"
                "时间字符串极值按 ISO 时间或字典序。truncated 表示展示不全。"
            ),
        )
    )
