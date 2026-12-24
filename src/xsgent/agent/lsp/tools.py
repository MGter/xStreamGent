"""C/C++ 语义导航工具：lsp_definition / lsp_references（基于 clangd）。

只有 PATH 里能找到 ``clangd`` 时才注册；服务器在第一次调用时才启动，每个工作区一个进程。
位置可以直接给 ``line`` / ``column``（1 起），也可以给 ``symbol``：用 tree-sitter 符号表
（outline 同款）在该文件里找到符号名所在的位置。准确的跨文件结果需要
``compile_commands.json``（工作区根目录或 ``build/`` 下）；找不到时结果里会提示生成方法。
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from xsgent.agent.lsp.client import Location, LspClient, LspError
from xsgent.agent.lsp.manager import LspManager, default_manager
from xsgent.agent.lsp.protocol import char_column, utf16_column
from xsgent.agent.result_tools import spill_output
from xsgent.agent.symbols.languages import SymbolError, language_for, parse_file
from xsgent.agent.symbols.model import find_matches
from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry

DEFAULT_REFERENCE_LIMIT = 50
MAX_REFERENCE_LIMIT = 500
COMPILE_COMMANDS = "compile_commands.json"
COMPILE_COMMANDS_HINT = (
    f"没有找到 {COMPILE_COMMANDS}（工作区根目录或 build/ 下），clangd 只能用默认编译参数猜测，"
    "跨文件结果可能不全或不准。CMake 项目可以这样生成："
    "cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -B build"
)
_C_FAMILY = ("c", "cpp")

# 工作区根 → 完整服务器命令
CommandFactory = Callable[[Path], list[str]]


class LspPositionArgs(BaseModel):
    """C/C++ 源码里的一个位置：行列号，或符号名。"""

    path: str = Field(description="C/C++ 文件路径，相对工作目录")
    line: int | None = Field(default=None, ge=1, description="行号，1 起（与 column 一起给）")
    column: int | None = Field(
        default=None, ge=1, description="列号，1 起，按字符计；指向标识符上的任意字符"
    )
    symbol: str | None = Field(
        default=None,
        description=(
            "代替 line/column：该文件里定义或声明的符号名（可带限定，如 Foo::bar），"
            "取它名字所在的位置"
        ),
    )


class LspRenameArgs(LspPositionArgs):
    new_name: str = Field(description="新名字")
    apply: bool = Field(default=False, description="false 只预览改动范围；true 写入文件")


class LspReferencesArgs(LspPositionArgs):
    """查找一个符号在整个工程里的所有引用。"""

    limit: int = Field(
        default=DEFAULT_REFERENCE_LIMIT,
        ge=1,
        le=MAX_REFERENCE_LIMIT,
        description="最多返回多少处引用",
    )


def find_clangd() -> str | None:
    """clangd 可执行文件：环境变量 XSGENT_CLANGD 指定路径（设为 off 表示禁用），否则查 PATH。"""
    override = os.environ.get("XSGENT_CLANGD", "").strip()
    if override.lower() in ("off", "0", "false", "no"):
        return None
    if override:
        return shutil.which(override)
    return shutil.which("clangd")


def find_compile_commands(root: Path) -> Path | None:
    """compile_commands.json 所在目录：工作区根或 build/；都没有返回 None。"""
    for directory in (root, root / "build"):
        if (directory / COMPILE_COMMANDS).is_file():
            return directory
    return None


def clangd_command_factory(clangd: str) -> CommandFactory:
    def build(root: Path) -> list[str]:
        command = [clangd, "--background-index", "--log=error", "--pch-storage=memory"]
        directory = find_compile_commands(root)
        if directory is not None and directory != root:
            command.append(f"--compile-commands-dir={directory}")
        return command

    return build


def _language_id(path: Path) -> str:
    language = language_for(path)
    if language is None or language.key not in _C_FAMILY:
        raise ToolError(
            f"lsp 工具只支持 C/C++ 源码文件：{path.name}；其他语言用 find_symbol / grep。"
        )
    return language.key


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise ToolError(f"无法读取文件：{exc}") from exc


def _symbol_position(path: Path, query: str, lines: list[str]) -> tuple[int, int]:
    """用 tree-sitter 符号表找到符号名所在的 (行, 字符列)，都是 0 起。"""
    try:
        result = parse_file(path)
    except SymbolError as exc:
        raise ToolError(f"无法按符号名定位（{exc}）；请改传 line 和 column。") from exc
    matches = find_matches(result, query)
    if not matches:
        raise ToolError(
            f"{path.name} 里没有符号 {query!r}；先用 outline 查看，或改传 line/column。"
        )
    if len(matches) > 1:
        rows = "\n".join(f"  {s.start}-{s.end}  {s.label()}" for s in matches[:20])
        raise ToolError(
            f"{path.name} 里有 {len(matches)} 个符号匹配 {query!r}，请传 line/column：\n{rows}"
        )
    symbol = matches[0]
    short = re.split(r"::|\.", symbol.name)[-1] or symbol.name  # 类外定义的 name 可能带 Foo::
    pattern = re.compile(rf"(?<!\w){re.escape(short)}(?!\w)")
    for row in range(symbol.start - 1, min(symbol.end, len(lines))):
        found = list(pattern.finditer(lines[row]))
        if found:
            # Foo::bar 这种类外定义：优先取 :: 后面那个（前面的 Foo 是类名）
            qualified = [m for m in found if lines[row][: m.start()].endswith("::")]
            return row, (qualified or found)[0].start()
    return symbol.start - 1, 0


def _resolve_position(args: LspPositionArgs, path: Path) -> tuple[int, int]:
    """返回 (0 起行号, UTF-16 列号)。"""
    lines = _read_lines(path)
    if args.symbol:
        row, col = _symbol_position(path, args.symbol, lines)
    elif args.line is not None and args.column is not None:
        row, col = args.line - 1, args.column - 1
        if row >= len(lines):
            raise ToolError(f"行号超出范围：文件只有 {len(lines)} 行")
    else:
        raise ToolError("需要 symbol，或者同时给 line 和 column")
    text = lines[row] if row < len(lines) else ""
    return row, utf16_column(text, col)


class _Formatter:
    """把 LSP 位置格式化成“路径:行:列  源码行”，同一个文件只读一次。"""

    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self._files: dict[Path, list[str]] = {}

    def line_text(self, path: Path, row: int) -> str:
        if path not in self._files:
            try:
                self._files[path] = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                self._files[path] = []
        lines = self._files[path]
        return lines[row] if 0 <= row < len(lines) else ""

    def format(self, location: Location) -> str:
        text = self.line_text(location.path, location.line)
        column = char_column(text, location.character) + 1
        shown = self.context.display_path(location.path.resolve()).as_posix()
        return f"{shown}:{location.line + 1}:{column}  {text.strip()}"


class LspTools:
    """持有服务器命令与管理器的工具实现。"""

    def __init__(self, command_factory: CommandFactory, manager: LspManager) -> None:
        self.command_factory = command_factory
        self.manager = manager

    async def _query(
        self,
        args: LspPositionArgs,
        context: ToolContext,
        call: Callable[[LspClient, Path, int, int], Awaitable[list[Location]]],
    ) -> tuple[list[Location], str]:
        path = context.resolve_path(args.path)
        if not path.is_file():
            raise ToolError(f"文件不存在：{args.path}")
        if context.telemetry is not None:
            context.telemetry.add_target_path(context.display_path(path).as_posix())
        language_id = _language_id(path)
        row, col = _resolve_position(args, path)
        root = context.root
        note = "" if find_compile_commands(root) is not None else COMPILE_COMMANDS_HINT

        async def action(client: LspClient) -> list[Location]:
            await client.sync_document(path, language_id)
            return await call(client, path, row, col)

        try:
            locations = await self.manager.with_client(self.command_factory(root), root, action)
        except LspError as exc:
            raise ToolError(f"clangd 查询失败：{exc}") from exc
        return locations, note

    async def definition(self, args: LspPositionArgs, context: ToolContext) -> str:
        locations, note = await self._query(args, context, lambda c, p, r, k: c.definition(p, r, k))
        formatter = _Formatter(context)
        if locations:
            body = f"定义（{len(locations)} 处）：\n" + "\n".join(
                formatter.format(loc) for loc in _unique(locations)
            )
        else:
            body = "没有找到定义（位置可能不在标识符上，或者 clangd 无法解析这个文件）。"
        return spill_output(body + (f"\n\n{note}" if note else ""), context)

    async def references(self, args: LspReferencesArgs, context: ToolContext) -> str:
        locations, note = await self._query(args, context, lambda c, p, r, k: c.references(p, r, k))
        locations = _unique(locations)
        formatter = _Formatter(context)
        if locations:
            shown = locations[: args.limit]
            header = f"引用 {len(locations)} 处" + (
                f"（只显示前 {args.limit} 处）：" if len(locations) > args.limit else "："
            )
            body = header + "\n" + "\n".join(formatter.format(loc) for loc in shown)
        else:
            body = "没有找到引用（clangd 后台索引可能还没建完，稍后可以再试一次）。"
        return spill_output(body + (f"\n\n{note}" if note else ""), context)

    async def _with_client(
        self,
        args: LspPositionArgs,
        context: ToolContext,
        call: Callable[[LspClient, Path, int, int], Awaitable[object]],
    ) -> tuple[object, str]:
        """在打开该文件的 clangd 上执行任意请求（hover / rename）。"""
        path = context.resolve_path(args.path)
        if not path.is_file():
            raise ToolError(f"文件不存在：{args.path}")
        if context.telemetry is not None:
            context.telemetry.add_target_path(context.display_path(path).as_posix())
        language_id = _language_id(path)
        row, col = _resolve_position(args, path)
        root = context.root
        note = "" if find_compile_commands(root) is not None else COMPILE_COMMANDS_HINT

        async def action(client: LspClient) -> object:
            await client.sync_document(path, language_id)
            return await call(client, path, row, col)

        try:
            result = await self.manager.with_client(self.command_factory(root), root, action)
        except LspError as exc:
            raise ToolError(f"clangd 查询失败：{exc}") from exc
        return result, note

    async def hover(self, args: LspPositionArgs, context: ToolContext) -> str:
        result, note = await self._with_client(args, context, lambda c, p, r, k: c.hover(p, r, k))
        text = str(result).strip() or "没有悬停信息（位置可能不在标识符上）。"
        return spill_output(text + (f"\n\n{note}" if note else ""), context)

    async def rename(self, args: LspRenameArgs, context: ToolContext) -> str:
        from xsgent.agent.permissions import SandboxMode

        result, note = await self._with_client(
            args, context, lambda c, p, r, k: c.rename(p, r, k, args.new_name)
        )
        edits = result if isinstance(result, dict) else {}
        if not edits:
            return "clangd 没有给出改名结果（位置不在可改名的符号上，或符号来自系统头文件）。" + (
                f"\n\n{note}" if note else ""
            )
        root = context.root
        outside = [path for path in edits if not path.resolve().is_relative_to(root)]
        if outside:
            raise ToolError(
                "改名会改到工作区之外的文件，已拒绝：" + ", ".join(str(p) for p in outside[:5])
            )
        summary = [
            f"  {path.relative_to(root).as_posix()}：{len(items)} 处"
            for path, items in sorted(edits.items())
        ]
        total = sum(len(items) for items in edits.values())
        header = f"改名为 {args.new_name}：{len(edits)} 个文件 {total} 处\n" + "\n".join(summary)
        if not args.apply:
            return header + "\n（预览；确认后用 apply=true 应用）" + (f"\n\n{note}" if note else "")
        if context.effective_policy.mode is SandboxMode.READ_ONLY:
            raise ToolError("只读模式下不能应用改名")
        for path, items in edits.items():
            _apply_text_edits(path, items)
            context.record_file(path)
            if context.telemetry is not None:
                context.telemetry.add_target_path(context.display_path(path).as_posix())
        return header + "\n已应用。建议随后编译确认。"


def _apply_text_edits(path: Path, edits: list[tuple[int, int, int, int, str]]) -> None:
    """按 LSP TextEdit（UTF-16 列）改写文件；从后往前应用避免位置漂移。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    def index(row: int, col16: int) -> int:
        if row >= len(lines):
            return len(text)
        return offsets[row] + char_column(lines[row], col16)

    for start_row, start_col, end_row, end_col, new_text in sorted(edits, reverse=True):
        start, end = index(start_row, start_col), index(end_row, end_col)
        text = text[:start] + new_text + text[end:]
    path.write_text(text, encoding="utf-8")


def _unique(locations: list[Location]) -> list[Location]:
    seen: set[tuple[Path, int, int]] = set()
    result: list[Location] = []
    for loc in locations:
        key = (loc.path, loc.line, loc.character)
        if key not in seen:
            seen.add(key)
            result.append(loc)
    return result


def register_lsp_tools(
    registry: ToolRegistry,
    *,
    command: Sequence[str] | None = None,
    manager: LspManager | None = None,
) -> bool:
    """注册 lsp_definition / lsp_references；找不到 clangd 且没传 command 时不注册，返回 False。"""
    factory: CommandFactory
    if command is not None:
        fixed = list(command)

        def fixed_command(root: Path) -> list[str]:
            return list(fixed)

        factory = fixed_command
    else:
        clangd = find_clangd()
        if clangd is None:
            return False
        factory = clangd_command_factory(clangd)
    tools = LspTools(factory, manager or default_manager())
    position_help = (
        "位置用 path + line + column（1 起），或 path + symbol（该文件里的符号名，"
        "如 Foo::bar）。路径相对工作区显示，并附上该行源码。"
    )
    registry.register(
        Tool(
            name="lsp_definition",
            description=(
                "C/C++ 语义跳转（clangd）：找某处标识符的真实定义，能跨文件、穿过头文件声明、"
                "理解重载、模板与宏。" + position_help + "只读，不需要审批。"
            ),
            args_model=LspPositionArgs,
            handler=tools.definition,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="lsp_references",
            description=(
                "C/C++ 查找引用（clangd）：列出一个函数/类/变量在整个工程里的所有使用位置"
                "（不会匹配注释、字符串和同名的其他符号），改名或改签名前用它确认影响范围。"
                + position_help
                + "需要 compile_commands.json 才完整。只读，不需要审批。"
            ),
            args_model=LspReferencesArgs,
            handler=tools.references,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="lsp_hover",
            description=(
                "C/C++ 悬停信息（clangd）：类型、签名、文档；对宏给出展开后的结果。"
                + position_help
                + "只读。"
            ),
            args_model=LspPositionArgs,
            handler=tools.hover,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="lsp_rename",
            description=(
                "C/C++ 语义改名（clangd）：跨文件改名一个符号，不误伤注释/字符串/同名符号。"
                "默认只预览，apply=true 才写入。" + position_help
            ),
            args_model=LspRenameArgs,
            handler=tools.rename,
        )
    )
    return True
