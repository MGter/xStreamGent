"""命令输出精简：把冗长的编译/测试/媒体/普通日志压成给模型看的结构化摘要。

全部是纯函数，不碰文件系统。入口 :func:`compact_output`：

1. 先对全文脱敏（password=、token=、Authorization: Bearer、api_key、cookie、AWS key 等 → ``***``）；
2. 输出不长（≤ 阈值）时原样返回（已脱敏）；
3. 否则按命令与内容自动选规则包：

   - ``compile-log``：GCC/Clang/CMake/Ninja/Make/MSVC。首个 error 的完整诊断块（含
     ``In file included from``、模板实例化链、note、源码与插入符行）、全部不同的 error（有上限）、
     去重计数的 warning、折叠进度行、保留结尾摘要与 ``make: *** ... Error N``；
   - ``test-output``：pytest / ctest / GoogleTest 的失败用例、失败回溯（有上限）与摘要行；
   - ``media-log``：FFmpeg 与媒体服务日志。流拓扑、每类 ERROR/WARN 首次出现、受影响任务 UUID，
     合并 ``non-existing PPS`` 之类高频刷屏、进度行只留最后一行、大 JSON 压成关键字段；
   - ``generic-log-fold``：时间戳/序号/地址/十六进制/UUID 归一化后折叠重复模板，
     ERROR/FATAL/panic/Traceback 原样保留；

4. 规则包输出仍超预算、超时（耗时预算熔断）或出现任何异常时，回退为“开头 + 结尾”
   （中间用 ``…省略 N 行…`` 标注），不会只保留开头。

每个规则包只对输入做一趟线性扫描。
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

# 超过任一阈值才精简；小输出原样返回（仍然脱敏）
COMPACT_THRESHOLD_CHARS = 4000
COMPACT_THRESHOLD_LINES = 120
# 只读源码/diff 查看命令（sed/grep/git diff 等）的放宽阈值：预算内原样保留，超限走 head-tail
INSPECT_THRESHOLD_CHARS = 8_000
INSPECT_THRESHOLD_LINES = 200
# 精简后交给模型的文本预算（字符）
DEFAULT_BUDGET_CHARS = 8_000
# 通用日志折叠的最小行数保护：行数很少（如 Python 紧凑汇总）时不按日志模板压扁字段
_GENERIC_SKIP_MAX_LINES = 40
# 单个规则包的耗时预算（秒），超时熔断回退开头 + 结尾
DEFAULT_TIME_BUDGET = 0.2
# 摘要里单行最多保留的字符数
MAX_KEPT_LINE_CHARS = 400
# 每扫描多少行检查一次耗时
_DEADLINE_STRIDE = 256

PACK_COMPILE = "compile-log"
PACK_TEST = "test-output"
PACK_MEDIA = "media-log"
PACK_GENERIC = "generic-log-fold"
PACK_HEAD_TAIL = "head-tail"


@dataclass(frozen=True)
class FilterResult:
    """精简结果。``pack`` 为 None 表示原文（已脱敏）原样返回。"""

    text: str  # 交给模型的文本
    pack: str | None  # 使用的规则包名；None=未精简；"head-tail"=回退
    original_chars: int  # 原文字符数
    original_lines: int  # 原文行数
    omitted_lines: int = 0  # 摘要里没有原样出现的行数（估算）
    fallback_reason: str | None = None  # 回退原因（超时/异常/超预算）

    @property
    def compacted(self) -> bool:
        """是否做过精简（是则应把原文留底）。"""
        return self.pack is not None


class _BudgetExceeded(Exception):
    """规则包耗时超过预算。"""


class _Deadline:
    """耗时预算熔断：每扫描若干行检查一次 time.monotonic()。"""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds
        self._tick = 0

    def check(self) -> None:
        self._tick += 1
        if self._tick % _DEADLINE_STRIDE == 0 and time.monotonic() > self._end:
            raise _BudgetExceeded


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

_SECRET_KEY = (
    r"[\w.-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey|"
    r"access[_-]?key|private[_-]?key|credential|cookie|session[_-]?id)[\w.-]*"
)
# key=value / key: value / "key": "value"（值为纯数字时不脱敏，避免误伤 max_tokens=4096）
_RE_KEY_VALUE = re.compile(
    rf"""(?ix)
    (?P<key>["']?{_SECRET_KEY}["']?)
    (?P<sep>\s*[=:]\s*)
    (?P<quote>["']?)
    (?P<value>(?!\d+(?:[\s"',;&)}}\]]|$))(?!\*\*\*)(?![=\w.]*\()[^\s"',;&)}}\]=][^\s"',;&)}}\]]*)
    """
)
_RE_AUTH_HEADER = re.compile(
    r"(?i)(?P<head>\b(?:proxy-)?authorization\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?P<scheme>(?:bearer|basic|token|digest)\s+)?(?P<value>[^\s\"',]+)"
)
_RE_BEARER = re.compile(r"(?i)\b(?P<head>bearer\s+)(?!\*\*\*)[A-Za-z0-9._~+/=-]{8,}")
_RE_COOKIE_HEADER = re.compile(r"(?im)^(?P<head>\s*(?:set-)?cookie\s*:\s*)(?!\*\*\*)\S.*$")
_RE_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_RE_URL_CREDENTIAL = re.compile(r"(?P<head>\b[a-zA-Z][\w+.-]*://[^\s:/@]+:)[^\s@/]+(?=@)")


def redact(text: str) -> str:
    """把常见敏感信息替换为 ``***``。"""
    if not text:
        return text
    text = _RE_AUTH_HEADER.sub(
        lambda m: f"{m.group('head')}{m.group('scheme') or ''}***",
        text,
    )
    text = _RE_COOKIE_HEADER.sub(lambda m: f"{m.group('head')}***", text)
    text = _RE_BEARER.sub(lambda m: f"{m.group('head')}***", text)
    text = _RE_KEY_VALUE.sub(
        lambda m: f"{m.group('key')}{m.group('sep')}{m.group('quote')}***",
        text,
    )
    text = _RE_AWS_KEY.sub("***", text)
    return _RE_URL_CREDENTIAL.sub(lambda m: f"{m.group('head')}***", text)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

_RE_EXIT_LINE = re.compile(
    r"(?i)(退出码|exit (?:code|status)|exited with|returned \d+ exit status|"
    r"\*\*\* .*Error \d+|build stopped|Error \d+\s*$)"
)
_RE_ISO_TS = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_RE_TIME = re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b")
_RE_DATE = re.compile(r"\b\d{4}[-/]\d{2}[-/]\d{2}\b")
_RE_SPACE_MS_TS = re.compile(r"\b\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \d{3}\b")
_RE_LOG_SEQ = re.compile(r"^\s*\[\d+\]\s+")
_RE_THREAD_ID = re.compile(r"\bT:\d+\b")
_RE_UUID = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"(?![0-9a-fA-F])"
)
_RE_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_RE_LONG_HEX = re.compile(
    r"(?<![0-9a-fA-F])(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}(?![0-9a-fA-F])"
)
_RE_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?")
_RE_SPACES = re.compile(r"\s+")
_RE_IMPORTANT = re.compile(
    r"(?i)\b(error|errors|fatal|panic|critical|crit|exception|traceback|segmentation fault|"
    r"core dumped|abort(?:ed)?|assert(?:ion)?|failed|failure)\b|\bERR\b|\bE\d{4}\b"
)
_RE_WARN = re.compile(r"(?i)\b(warn|warning)\b")


def normalize_template(line: str) -> str:
    """把一行日志归一化成模板：时间戳/序号/线程/UUID/地址/十六进制/数字替换为占位符。"""
    line = _RE_LOG_SEQ.sub("", line)
    line = _RE_ISO_TS.sub("<TS>", line)
    line = _RE_SPACE_MS_TS.sub("<TS>", line)
    line = _RE_DATE.sub("<DATE>", line)
    line = _RE_TIME.sub("<TIME>", line)
    line = _RE_THREAD_ID.sub("T:<N>", line)
    line = _RE_UUID.sub("<UUID>", line)
    line = _RE_HEX.sub("<HEX>", line)
    line = _RE_LONG_HEX.sub("<HEX>", line)
    line = _RE_NUMBER.sub("<N>", line)
    return _RE_SPACES.sub(" ", line).strip()


def _clip(line: str, limit: int = MAX_KEPT_LINE_CHARS) -> str:
    """单行过长时截断并注明原长度。"""
    if len(line) <= limit:
        return line
    return line[:limit] + f"…[本行共 {len(line)} 字符]"


def _with_count(line: str, count: int) -> str:
    return f"{line}  (×{count})" if count > 1 else line


def _cap_block(lines: list[str], limit: int, *, head: int | None = None) -> list[str]:
    """块超过 limit 行时保留开头 head 行 + 结尾，中间标注省略行数。"""
    if len(lines) <= limit:
        return lines
    head_n = head if head is not None else limit // 3
    tail_n = max(limit - head_n, 1)
    omitted = len(lines) - head_n - tail_n
    return [*lines[:head_n], f"…省略 {omitted} 行…", *lines[-tail_n:]]


def _head_tail_lines(lines: list[str], limit: int) -> list[str]:
    """行列表超过 limit 时保留开头一半与结尾一半。"""
    if len(lines) <= limit:
        return lines
    head_n = limit // 2
    return _cap_block(lines, limit, head=head_n)


_ERROR_ANCHOR_RE = re.compile(
    r"(?i)(traceback|error:|exception|assert|failed|panic|segmentation fault|abort|timeout)"
)


def _trim_preserving_errors(text: str, budget: int) -> tuple[str, int]:
    """审计修复 #7：超预算裁剪时先保底保留含报错/Traceback 的上下文窗口，再用剩余预算取头尾。"""
    if len(text) <= budget:
        return text, 0
    lines = text.splitlines()
    if len(lines) <= 8:
        return head_tail(text, budget)
    err_indices: list[int] = [
        i for i, ln in enumerate(lines) if _ERROR_ANCHOR_RE.search(ln)
    ]
    if not err_indices:
        return head_tail(text, budget)
    err_budget = max(400, int(budget * 0.55))
    keep_err: set[int] = set()
    used_err = 0
    for idx in err_indices:
        for j in range(max(0, idx - 2), min(len(lines), idx + 6)):
            if j in keep_err:
                continue
            cost = len(lines[j]) + 1
            if used_err + cost > err_budget:
                break
            keep_err.add(j)
            used_err += cost
        if used_err >= err_budget:
            break
    if not keep_err:
        return head_tail(text, budget)
    rem_budget = max(200, budget - used_err - 80)
    head_budget = rem_budget // 2
    tail_budget = rem_budget - head_budget
    keep: set[int] = set(keep_err)
    used_h = 0
    for i in range(len(lines)):
        if i in keep:
            continue
        cost = len(lines[i]) + 1
        if used_h + cost > head_budget:
            break
        keep.add(i)
        used_h += cost
    used_t = 0
    for i in range(len(lines) - 1, -1, -1):
        if i in keep:
            continue
        cost = len(lines[i]) + 1
        if used_t + cost > tail_budget:
            break
        keep.add(i)
        used_t += cost
    ordered = sorted(keep)
    out: list[str] = []
    prev = -1
    omitted = 0
    for idx in ordered:
        if prev >= 0 and idx > prev + 1:
            gap = idx - prev - 1
            omitted += gap
            out.append(f"...[省略 {gap} 行]...")
        out.append(lines[idx])
        prev = idx
    if prev < len(lines) - 1:
        gap = len(lines) - 1 - prev
        omitted += gap
        out.append(f"...[省略末尾 {gap} 行]...")
    result = "\n".join(out)
    if len(result) > budget:
        return head_tail(result, budget)
    return result, omitted


def head_tail(text: str, budget: int = DEFAULT_BUDGET_CHARS) -> tuple[str, int]:
    """回退策略：保留开头约 40% 与结尾约 60% 预算的行，中间标注省略行数。

    中间段里的退出码/构建失败行（如 ``make: *** ... Error 2``）也会保留，避免丢失。
    返回 (文本, 省略的行数)。
    """
    if len(text) <= budget:
        return text, 0
    lines = text.splitlines()
    if len(lines) <= 2:  # 极少数超长行：按字符截头尾
        head_chars = budget * 2 // 5
        tail_chars = budget - head_chars
        omitted_chars = len(text) - head_chars - tail_chars
        return (
            f"{text[:head_chars]}\n…省略 {omitted_chars} 字符…\n{text[-tail_chars:]}",
            0,
        )
    head_budget = budget * 2 // 5
    tail_budget = budget - head_budget - 200
    head: list[str] = []
    used = 0
    index = 0
    while index < len(lines):
        line = _clip(lines[index], max(head_budget // 4, 80))
        if head and used + len(line) + 1 > head_budget:
            break
        head.append(line)
        used += len(line) + 1
        index += 1
    tail: list[str] = []
    used = 0
    back = len(lines) - 1
    while back >= index:
        line = _clip(lines[back], max(tail_budget // 4, 80))
        if tail and used + len(line) + 1 > tail_budget:
            break
        tail.append(line)
        used += len(line) + 1
        back -= 1
    tail.reverse()
    middle = lines[index : back + 1]
    if not middle:
        return "\n".join([*head, *tail]), 0
    rescued = [_clip(line) for line in middle if _RE_EXIT_LINE.search(line)][-5:]
    omitted = len(middle) - len(rescued)
    out = [*head, f"…省略 {omitted} 行…", *rescued]
    if rescued:
        out.append("…")
    out.extend(tail)
    return "\n".join(out), omitted


# ---------------------------------------------------------------------------
# 规则包选择
# ---------------------------------------------------------------------------

_RE_CMD_TEST_EXE = re.compile(
    r"(?i)^(?:py\.?test|ctest|gtest|unittest|.*_tests?|tests?_\w+)$"
)
_RE_CMD_COMPILE_EXE = re.compile(
    r"(?i)^(?:c?make|gmake|ninja|gcc|g\+\+|clang(?:\+\+)?|c\+\+|cc|cl(?:\.exe)?|"
    r"msbuild|meson|scons|colcon|nvcc)$"
)
_RE_CMD_MEDIA_EXE = re.compile(
    r"(?i)^(?:ffmpeg|ffprobe|gst-launch(?:-[\d.]+)?|xstreamtool|xstreamdog)$"
)
# ffprobe 的结构化查询参数：输出需保留文件→流对应关系，不走 media-log 全局频次折叠
_FFPROBE_STRUCTURED_FLAGS = frozenset(
    {
        "-show_entries",
        "-show_format",
        "-show_streams",
        "-show_packets",
        "-show_frames",
        "-show_programs",
        "-show_chapters",
        "-show_error",
        "-of",
        "-print_format",
    }
)
_NEUTRAL_COMMANDS = frozenset({"cd", "echo", "printf", "true", "false", "pwd", "export", "unset"})
_INSPECT_COMMANDS = frozenset(
    {
        "cat",
        "sed",
        "head",
        "tail",
        "nl",
        "less",
        "more",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "awk",
        "gawk",
        "cut",
        "sort",
        "uniq",
        "wc",
        "ls",
        "find",
        "tree",
        "stat",
        "file",
        "strings",
        "nm",
        "readelf",
        "objdump",
        "sha256sum",
        "md5sum",
        "iconv",
        "tr",
        "readlink",
        "dirname",
        "basename",
        "jq",
        "yq",
        "diff",
        "bat",
        "which",
        "realpath",
    }
)
_GIT_INSPECT_SUBCOMMANDS = frozenset(
    {"diff", "show", "log", "status", "blame", "grep", "ls-files", "rev-parse", "branch", "tag"}
)
# 结构化/表格状态命令（仅用于 detect_pack 避免误走日志折叠；不影响只读并发判定）
_STRUCTURED_COMMANDS = frozenset(
    {
        "ps",
        "top",
        "htop",
        "df",
        "du",
        "free",
        "lsblk",
        "lscpu",
        "ip",
        "ss",
        "netstat",
        "systemctl",
        "uname",
        "id",
        "env",
        "printenv",
    }
)
_RE_STRUCTURED_START = re.compile(r"^\s*(?:[\[{]|dict_keys\(|dict_values\(|UID\s+PID|PID\s+)")
_RE_JSON_LINE = re.compile(r'^\s*(?:"[^"]+"\s*:|[\[{}\]],?\s*$)')
_RE_LS_LINE = re.compile(r"^(?:total \d+|[dlcbps-][rwxstST-]{9}[.+@]?\s+\d+\s+)")
_GIT_OPTS_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_FLAGS_WITH_ARG: dict[str, frozenset[str]] = {
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "nice": frozenset({"-n"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
}


def _split_shell_segments(command: str) -> list[str]:
    """按 && / || / ; / | / 换行拆分 shell 命令，跳过引号与转义内的分隔符。"""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if escaped:
            buf.append(ch)
            escaped = False
            index += 1
            continue
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            index += 1
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            index += 1
            continue
        if ch in ("'", '"'):
            buf.append(ch)
            quote = ch
            index += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            index += 1
            continue
        if ch in ("&", "|"):
            # `2>&1` / `>&2` / `&>` 中的 `&` 属于流重定向，不是后台分隔符
            if ch == "&" and (
                (index > 0 and command[index - 1] == ">")
                or (index + 1 < length and command[index + 1] == ">")
            ):
                buf.append(ch)
                index += 1
                continue
            if index + 1 < length and command[index + 1] == ch:
                index += 2
            else:
                index += 1
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            continue
        buf.append(ch)
        index += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _tokenize_head(segment: str, limit: int = 12) -> list[str]:
    """轻量切分前若干个词元（保留参数大致结构，不对奇怪引号抛异常）。"""
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in segment:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote is not None:
            if ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
                if len(tokens) >= limit:
                    break
            continue
        buf.append(ch)
    if buf and len(tokens) < limit:
        tokens.append("".join(buf))
    return tokens


def _unwrap_command(tokens: list[str]) -> tuple[str, list[str]]:
    """剥离前导环境赋值与常见包装器（timeout/uv run/env/sudo/python -m），返回 (程序名, 参数)。"""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN.match(tok):
            idx += 1
            continue
        base = tok.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        if base in ("sudo", "time", "command", "nohup"):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if base in _WRAPPER_FLAGS_WITH_ARG:
            flags_with_arg = _WRAPPER_FLAGS_WITH_ARG[base]
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in flags_with_arg and idx < len(tokens):
                    idx += 1
            if base == "timeout" and idx < len(tokens):
                idx += 1  # 跳过时长参数（如 28 / 30s）
            continue
        if (
            base in ("uv", "poetry", "pipenv")
            and idx + 1 < len(tokens)
            and tokens[idx + 1] == "run"
        ):
            idx += 2
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if base == "npx":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if base.startswith("python") and idx + 2 < len(tokens) and tokens[idx + 1] == "-m":
            return tokens[idx + 2].lower(), tokens[idx + 3 :]
        return base, tokens[idx + 1 :]
    return "", []


def _git_subcommand(args: list[str]) -> str:
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in _GIT_OPTS_WITH_ARG:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        return arg.lower()
    return ""


def _is_ffprobe_structured(exe: str, args: list[str]) -> bool:
    """判断是否为结构化查询型 ffprobe 命令（如 -show_entries / -of json）。"""
    if exe != "ffprobe":
        return False
    return any(arg.split("=", 1)[0].lower() in _FFPROBE_STRUCTURED_FLAGS for arg in args)


def _has_structured_ffprobe(command: str | None) -> bool:
    """整条命令里是否含结构化查询型 ffprobe 子命令。"""
    if not command:
        return False
    for seg in _split_shell_segments(command):
        exe, args = _unwrap_command(_tokenize_head(seg, limit=64))
        if _is_ffprobe_structured(exe, args):
            return True
    return False


def _segment_pack(segment: str) -> str | None:
    """按单个子命令的执行程序名（不含普通文件路径参数）识别规则包。"""
    tokens = _tokenize_head(segment, limit=32)
    exe, args = _unwrap_command(tokens)
    if not exe:
        return None
    if _is_ffprobe_structured(exe, args):
        return None
    if _RE_CMD_MEDIA_EXE.match(exe):
        return PACK_MEDIA
    if _RE_CMD_TEST_EXE.match(exe) or any(a.startswith("--gtest_") for a in args):
        return PACK_TEST
    sub = args[0].lower() if args else ""
    if exe in ("go", "cargo") and sub == "test":
        return PACK_TEST
    if exe in ("npm", "pnpm", "yarn") and (
        sub == "test" or (sub == "run" and len(args) > 1 and args[1].lower() == "test")
    ):
        return PACK_TEST
    if exe in ("make", "gmake", "ninja") and any(a.lower() in ("test", "check") for a in args):
        return PACK_TEST
    if _RE_CMD_COMPILE_EXE.match(exe):
        return PACK_COMPILE
    if exe in ("cargo", "bazel") and sub in ("build", "check"):
        return PACK_COMPILE
    return None


def _is_inspect_command(command: str | None) -> bool:
    """整条命令是否全部由只读源码/文本/git 查看命令组成（不应走日志折叠或测试摘要）。"""
    if not command or not command.strip():
        return False
    segments = _split_shell_segments(command)
    saw_inspect = False
    for seg in segments:
        if _segment_pack(seg) is not None:
            return False
        tokens = _tokenize_head(seg)
        exe, args = _unwrap_command(tokens)
        if not exe or exe in _NEUTRAL_COMMANDS:
            continue
        if exe in _INSPECT_COMMANDS:
            saw_inspect = True
            continue
        if exe == "git" and _git_subcommand(args) in _GIT_INSPECT_SUBCOMMANDS:
            saw_inspect = True
            continue
        return False
    return saw_inspect


def _is_dev_null_redirect(command: str, gt_index: int) -> int | None:
    """若 ``gt_index`` 处的 ``>`` / ``>>`` 重定向目标是 ``/dev/null``，返回跳过后的下标。"""
    length = len(command)
    pos = gt_index + 1
    if pos < length and command[pos] == ">":
        pos += 1
    while pos < length and command[pos] in (" ", "\t"):
        pos += 1
    target = "/dev/null"
    if not command.startswith(target, pos):
        return None
    end = pos + len(target)
    if end == length or command[end] in (" ", "\t", "\n", ";", "&", "|", ")"):
        return end
    return None


def _has_unsafe_shell_redirect(command: str) -> bool:
    """检查引号外是否含文件写入重定向（> / >>），放行标准流合并与 /dev/null 丢弃。"""
    quote: str | None = None
    escaped = False
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if quote is not None:
            if ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            index += 1
            continue
        if ch == "\\":
            escaped = True
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            index += 1
            continue
        if ch == ">":
            # 放行 2>&1 / 1>&2 流合并，以及指向 /dev/null 的丢弃重定向
            tail = command[index : index + 3]
            if tail in (">&1", ">&2"):
                index += 3
                continue
            devnull_end = _is_dev_null_redirect(command, index)
            if devnull_end is not None:
                index = devnull_end
                continue
            return True
        if ch == "`" or (ch == "$" and index + 1 < length and command[index + 1] == "("):
            return True  # 命令替换内部可能包含副作用命令
        index += 1
    return False


def _tokenize_all(segment: str, *, max_tokens: int = 512) -> list[str] | None:
    """完整切分一段 shell 命令的词元；超长或引号/转义未闭合时返回 None（保守拒绝）。"""
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in segment:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote is not None:
            if ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
                if len(tokens) > max_tokens:
                    return None
            continue
        buf.append(ch)
    if escaped or quote is not None:
        return None
    if buf:
        tokens.append("".join(buf))
        if len(tokens) > max_tokens:
            return None
    return tokens


_RE_AWK_UNSAFE = re.compile(
    r"\bsystem\s*\(|\bgetline\b|>>|\|&|(?:\bprint(?:f)?\b[^;}\n]*[>|])|>\s*[\"'/]"
)
_FIND_UNSAFE_FLAGS = frozenset(
    {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
_GIT_BRANCH_READ_ONLY_FLAGS = frozenset(
    {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-l",
        "--list",
        "-v",
        "-vv",
        "--verbose",
        "--show-current",
        "--no-color",
        "--no-abbrev",
        "-i",
        "--ignore-case",
        "--no-column",
    }
)
_GIT_BRANCH_READ_ONLY_OPTS = frozenset(
    {
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "--sort",
        "--format",
        "--color",
        "--abbrev",
        "--column",
    }
)
_GIT_TAG_READ_ONLY_FLAGS = frozenset(
    {"-l", "--list", "-v", "--verify", "--no-color", "-i", "--ignore-case", "--no-column"}
)
_GIT_TAG_READ_ONLY_OPTS = frozenset(
    {
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "--sort",
        "--format",
        "--color",
        "--column",
        "-n",
    }
)


def _is_unsafe_sed_script(script: str) -> bool:
    """检测 sed 脚本是否包含写文件（w/W）或执行命令（e）动作。"""
    # 按行与分号粗切，再跳过地址前缀检查动作字或 s/// 标志位
    pos = 0
    length = len(script)
    while pos < length:
        while pos < length and script[pos] in " \t;\r\n":
            pos += 1
        if pos >= length:
            break
        # 跳过行号 / $ / , / ! / { / } / 正则地址 /.../
        while pos < length:
            ch = script[pos]
            if ch.isdigit() or ch in "$,!{} \t":
                pos += 1
                continue
            if ch == "/":
                pos += 1
                while pos < length and script[pos] != "/":
                    if script[pos] == "\\":
                        pos += 1
                    pos += 1
                pos += 1
                continue
            break
        if pos >= length:
            break
        cmd = script[pos]
        if cmd in ("w", "W", "e"):
            return True
        if cmd == "s" and pos + 1 < length:
            delim = script[pos + 1]
            pos += 2
            seen = 0
            while pos < length and seen < 2:
                if script[pos] == "\\":
                    pos += 2
                    continue
                if script[pos] == delim:
                    seen += 1
                pos += 1
            # 检查 s 命令标志位
            while pos < length and script[pos] not in ";\r\n}":
                if script[pos] in ("w", "W", "e"):
                    return True
                pos += 1
            continue
        # 其他命令跳到下一个分隔符
        while pos < length and script[pos] not in ";\r\n}":
            pos += 1
    return False


def _is_unsafe_sed(args: list[str]) -> bool:
    scripts: list[str] = []
    has_expr_flag = False
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            idx += 1
            break
        if (
            arg == "-i"
            or arg.startswith("-i")
            or arg == "--in-place"
            or arg.startswith("--in-place=")
        ):
            return True
        if arg == "-f" or arg.startswith("-f") or arg == "--file" or arg.startswith("--file="):
            return True
        if arg == "-e" or arg == "--expression":
            has_expr_flag = True
            if idx + 1 >= len(args):
                return True
            scripts.append(args[idx + 1])
            idx += 2
            continue
        if arg.startswith("-e") and len(arg) > 2:
            has_expr_flag = True
            scripts.append(arg[2:])
            idx += 1
            continue
        if arg.startswith("--expression="):
            has_expr_flag = True
            scripts.append(arg.split("=", 1)[1])
            idx += 1
            continue
        if arg.startswith("-") and arg != "-":
            # 组合短选项（如 -ni、-ne）
            if not arg.startswith("--") and "i" in arg[1:]:
                return True
            if not arg.startswith("--") and "f" in arg[1:]:
                return True
            idx += 1
            continue
        if not has_expr_flag and not scripts:
            scripts.append(arg)
        idx += 1
    return any(_is_unsafe_sed_script(s) for s in scripts)


def _is_unsafe_awk(args: list[str]) -> bool:
    scripts: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            idx += 1
            break
        if arg in ("-f", "--file", "-i", "--include", "-l", "--load"):
            return True
        if arg.startswith(("-f", "--file=", "-i", "--include=", "-l", "--load=")):
            return True
        if arg in ("-F", "-v", "--assign"):
            idx += 2
            continue
        if arg.startswith("-") and arg != "-":
            idx += 1
            continue
        scripts.append(arg)
        break
    return any(_RE_AWK_UNSAFE.search(s) for s in scripts)


def _is_read_only_git_branch_or_tag(sub: str, args: list[str]) -> bool:
    """严格白名单判断 ``git branch`` / ``git tag`` 是否纯只读（拒绝一切位置参数）。"""
    # 跳过全局 git 选项并定位 subcommand 后的参数
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in _GIT_OPTS_WITH_ARG:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        # 命中子命令自身
        idx += 1
        break
    sub_args = args[idx:]
    flags = _GIT_BRANCH_READ_ONLY_FLAGS if sub == "branch" else _GIT_TAG_READ_ONLY_FLAGS
    opts = _GIT_BRANCH_READ_ONLY_OPTS if sub == "branch" else _GIT_TAG_READ_ONLY_OPTS
    pos = 0
    while pos < len(sub_args):
        tok = sub_args[pos]
        if tok in flags:
            pos += 1
            continue
        if tok in opts:
            # 必须带选项值（且不能是另一个选项）
            if pos + 1 >= len(sub_args) or sub_args[pos + 1].startswith("-"):
                return False
            pos += 2
            continue
        if "=" in tok:
            opt_name = tok.split("=", 1)[0]
            if opt_name in opts:
                pos += 1
                continue
        # 任何未知选项或位置参数（如 `git branch new-branch`、`git tag v1.0`）一律拒绝
        return False
    return True


def is_read_only_shell_command(command: str | None) -> bool:
    """严格判断一条 shell 命令是否完全无写入副作用，可用于工具批内自动并发。"""
    if not command or not command.strip() or _has_unsafe_shell_redirect(command):
        return False
    segments = _split_shell_segments(command)
    saw_inspect = False
    for seg in segments:
        if _segment_pack(seg) is not None:
            return False
        tokens = _tokenize_all(seg)
        if tokens is None:
            return False
        exe, args = _unwrap_command(tokens)
        if not exe or exe in _NEUTRAL_COMMANDS:
            continue
        if exe == "sed" and _is_unsafe_sed(args):
            return False
        if exe in ("awk", "gawk") and _is_unsafe_awk(args):
            return False
        if exe in ("sort", "iconv") and any(
            a == "-o" or a.startswith("-o") or a == "--output" or a.startswith("--output=")
            for a in args
        ):
            return False
        if exe == "find" and any(a in _FIND_UNSAFE_FLAGS for a in args):
            return False
        if exe == "git":
            sub = _git_subcommand(args)
            if sub not in _GIT_INSPECT_SUBCOMMANDS:
                return False
            if sub in ("branch", "tag") and not _is_read_only_git_branch_or_tag(sub, args):
                return False
            saw_inspect = True
            continue
        if exe in _INSPECT_COMMANDS:
            saw_inspect = True
            continue
        return False
    return saw_inspect


_RE_SIG_COMPILE = re.compile(
    r"(\.(?:c|cc|cpp|cxx|c\+\+|h|hh|hpp|hxx|ipp|inl|cu|m|mm)(?::\d+){1,2}: "
    r"(?:fatal error|error|warning|note):|"
    r"^\[\s*\d+%\]|^\[\d+/\d+\]|make(?:\[\d+\])?: \*\*\*|\berror C\d{4}\b|\bwarning C\d{4}\b|"
    r"^CMake (?:Error|Warning)|undefined reference to|^collect2: )"
)
_RE_SIG_TEST = re.compile(
    r"(^=+ .*(?:passed|failed|error|test session starts|FAILURES|short test summary).* =+$|"
    r"^(?:FAILED|ERROR|PASSED) \S+::|^\[ +(?:RUN|OK|FAILED|PASSED|SKIPPED) +\]|^\[=+\]|"
    r"\d+% tests passed|^\s*\d+/\d+ Test +#\d+:|^The following tests FAILED:|"
    r"^\S+\.py [.FEsxX]+)"
)
_RE_SIG_MEDIA = re.compile(
    r"(^\s*(?:Input|Output) #\d+|^\s*Stream #\d+:\d+|^\s*Duration: |frame=\s*\d+ +fps=|"
    r"non-existing PPS|decode_slice_header|no frame!|^\[(?:h264|hevc|aac|rtsp|mpegts|flv|"
    r"libx264|mp4|mov,mp4[^\]]*) @ 0x|\bmax delay reached\b|\bRTP: |"
    r"^\s*(?:\[\d+\]\s+)?\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[ .]\d{3}:?\s+"
    r"(?:DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL)\b|"
    r"\[Antares Engine\]|plugin\[[^\]]+\]|PassbyTaskEncoder|decoder_cpu|mpegts_mux|"
    r"ff_demuxer|FFmpegDecoder|FfmpegEncoder|FieldCombiner|shm_recv|shm_send|"
    r"\[m\] \[(?:info|warn|error|debug)\]|C2B (?:http|status)\(|B2C B2C_TASK=|"
    r"\bdma drop=|task run status update:|/c804/alarm)"
)


def _is_structured_command(command: str | None) -> bool:
    """整条命令是否仅输出结构化/表格状态（不应按日志模板折叠）。"""
    if not command or not command.strip():
        return False
    saw_structured = False
    for seg in _split_shell_segments(command):
        if _segment_pack(seg) is not None:
            return False
        exe, args = _unwrap_command(_tokenize_head(seg))
        if not exe or exe in _NEUTRAL_COMMANDS:
            continue
        if exe in _STRUCTURED_COMMANDS or exe in _INSPECT_COMMANDS:
            saw_structured = True
            continue
        if exe == "git" and _git_subcommand(args) in _GIT_INSPECT_SUBCOMMANDS:
            saw_structured = True
            continue
        return False
    return saw_structured


def _looks_structured_output(text: str) -> bool:
    """轻量识别 JSON / dict / ls -l 等结构化输出，避免 generic-log-fold 破坏字段关系。

    允许前面带少量标题或分隔行（如 ``===== NEW =====``、``cards/configs: 1``），
    不再只看第一行，避免脚本打印分组标题后被误判为普通日志。
    """
    sample = [line for line in text.splitlines() if line.strip()][:80]
    if len(sample) < 4:
        return False
    if any(_RE_STRUCTURED_START.search(line) for line in sample[:5]) and any(
        line.lstrip().startswith(("UID ", "PID ", "dict_keys(", "dict_values("))
        for line in sample[:5]
    ):
        return True
    json_hits = sum(1 for line in sample if _RE_JSON_LINE.search(line))
    if json_hits >= max(4, int(len(sample) * 0.45)):
        return True
    ls_hits = sum(1 for line in sample if _RE_LS_LINE.search(line))
    return ls_hits >= max(4, int(len(sample) * 0.5))


def detect_pack(command: str | None, text: str) -> str:
    """按命令与内容特征选择规则包。

    只读源码/diff 查看命令默认走 ``head-tail``（保留原文结构，不误判测试日志）；
    但若内容明确命中媒体 / 2050 日志签名（>=3 行），依然交给 ``media-log`` 做语义合并。
    未命中 compile/test/media 时，结构化/表格状态输出同样走 ``head-tail``，
    避免 ``generic-log-fold`` 误折 JSON、ps、ls 等内容。
    """
    scores = {PACK_COMPILE: 0, PACK_TEST: 0, PACK_MEDIA: 0}
    if command:
        for seg in _split_shell_segments(command):
            hit = _segment_pack(seg)
            if hit is not None:
                scores[hit] += 20
                break
    # 结构化 ffprobe（除非同命令还跑了 ffmpeg 等日志型工具）优先保留文件→流上下文
    if scores[PACK_MEDIA] < 20 and _has_structured_ffprobe(command):
        return PACK_HEAD_TAIL
    inspect_only = _is_inspect_command(command)
    for line in text.splitlines():
        if _RE_SIG_MEDIA.search(line):
            scores[PACK_MEDIA] += 1
        if not inspect_only:
            if _RE_SIG_TEST.search(line):
                scores[PACK_TEST] += 1
            if _RE_SIG_COMPILE.search(line):
                scores[PACK_COMPILE] += 1
    if inspect_only:
        return PACK_MEDIA if scores[PACK_MEDIA] >= 3 else PACK_HEAD_TAIL
    best = max(scores, key=lambda name: scores[name])
    if scores[best] >= 3:
        return best
    if _is_structured_command(command) or _looks_structured_output(text):
        return PACK_HEAD_TAIL
    return PACK_GENERIC


# ---------------------------------------------------------------------------
# compile-log
# ---------------------------------------------------------------------------

_RE_DIAG = re.compile(
    r"^(?P<loc>\S.*?):(?P<line>\d+)(?::(?P<col>\d+))?: "
    r"(?P<sev>fatal error|error|warning|note|remark): (?P<msg>.*)$"
)
_RE_MSVC_DIAG = re.compile(
    r"^(?P<loc>\S.*?)\((?P<line>\d+)(?:,(?P<col>\d+))?\)\s*: "
    r"(?P<sev>fatal error|error|warning|note) (?P<code>[A-Z]+\d+)\s*: (?P<msg>.*)$"
)
_RE_TOOL_DIAG = re.compile(
    r"^(?P<loc>(?:/\S*/)?(?:ld|ld\.lld|ld\.gold|lld|collect2|cc1plus|cc1|clang|gcc|g\+\+|"
    r"c\+\+|nvcc|ar|link|LINK)(?:\.exe)?)\s*: (?P<sev>fatal error|error|warning|note)\s*"
    r"(?:[A-Z]+\d+\s*)?: ?(?P<msg>.*)$"
)
_RE_UNDEFINED_REF = re.compile(r"(?:undefined reference to|multiple definition of|cannot find -l)")
_RE_CMAKE_DIAG = re.compile(r"^CMake (?P<sev>Error|Warning)(?: \(dev\))?(?: at (?P<loc>.*))?:")
_RE_CONTEXT = re.compile(
    r"^(?:In file included from |\s+from \S+:\d+[:,]|\S.*: In (?:function|member function|"
    r"static member function|constructor|destructor|instantiation of|substitution of|"
    r"lambda function|copy constructor)|\S.*: At (?:global|top level)|\S.*:\d+:\d+:\s+"
    r"(?:required|recursively required) (?:from|by))"
)
_RE_CONTINUATION = re.compile(r"^(?:\s+\S|\s*\d+\s*\||\s*\|\s|\s*\^|\s*~+\^?~*)")
_RE_PROGRESS = re.compile(
    r"^(?:\[\s*\d+%\]|\[\d+/\d+\]|Scanning dependencies of target|"
    r"Consolidate compiler generated dependencies|make(?:\[\d+\])?: (?:Entering|Leaving) "
    r"directory|-- (?!Configuring incomplete|Build files have been written|Configuring done|"
    r"Generating done)|\s*(?:CC|CXX|LD|AR|AS|CCLD|CXXLD|GEN)\s+\S)"
)
_RE_COMPILE_SUMMARY = re.compile(
    r"(?:^make(?:\[\d+\])?: \*\*\*|^g?make(?:\[\d+\])?: .*Error \d+|^ninja: (?:build stopped|"
    r"error)|^FAILED: |^collect2: |^\d+ (?:errors?|warnings?)(?: and \d+ (?:errors?|warnings?))?"
    r" generated|Build (?:FAILED|succeeded)|^-- (?:Configuring incomplete|Build files have been "
    r"written|Configuring done|Generating done)|^\s*\d+ (?:Warning|Error)\(s\)|"
    r"error: ld returned|^Error: |^ERROR: |\bexited with code\b|\bfailed with exit code\b)"
)
_RE_WFLAG = re.compile(r"\[-W[^\]]+\]")

_MAX_FIRST_ERROR_LINES = 60
_MAX_OTHER_ERROR_LINES = 12
_MAX_DISTINCT_ERRORS = 30
_MAX_DISTINCT_WARNINGS = 25
_MAX_OTHER_LINES = 40
_MAX_SUMMARY_LINES = 30


class _Block:
    """一个诊断块：前置上下文 + 头行 + 后续 note/源码/插入符行。"""

    __slots__ = ("count", "header", "header_index", "key", "lines", "severity")

    def __init__(self, severity: str, key: str, header: str, lines: list[str]) -> None:
        self.severity = severity
        self.key = key
        self.header = header
        self.lines = lines
        self.header_index = len(lines) - 1  # 头行在 lines 里的位置（前面是上下文行）
        self.count = 1

    def rendered(self, limit: int, head: int) -> list[str]:
        """头行带上重复次数，整体按行数上限截断。"""
        lines = list(self.lines)
        lines[self.header_index] = _with_count(lines[self.header_index], self.count)
        return _cap_block(lines, limit, head=head)


def _diag_header(line: str) -> tuple[str, str] | None:
    """识别诊断头行，返回 (严重级别, 去重键)；不是诊断头返回 None。"""
    match = _RE_DIAG.match(line) or _RE_MSVC_DIAG.match(line)
    if match:
        sev = match.group("sev")
        sev = "error" if sev == "fatal error" else sev
        msg = match.group("msg")
        if sev == "warning":
            # warning 按“消息模板 + -W 标志”去重，位置不同也算同类
            flag = _RE_WFLAG.search(msg)
            return sev, f"{normalize_template(msg)}|{flag.group(0) if flag else ''}"
        return sev, f"{match.group('loc')}:{match.group('line')}:{msg}"
    match = _RE_TOOL_DIAG.match(line)
    if match:
        sev = match.group("sev")
        return ("error" if sev == "fatal error" else sev), line
    match = _RE_CMAKE_DIAG.match(line)
    if match:
        return match.group("sev").lower(), line
    if _RE_UNDEFINED_REF.search(line):
        return "error", normalize_template(line)
    return None


def _pack_compile(lines: list[str], deadline: _Deadline) -> list[str]:
    blocks: list[_Block] = []
    by_key: dict[tuple[str, str], _Block] = {}
    pending: list[str] = []  # 尚未归属的上下文行（In file included from / 实例化链）
    current: _Block | None = None
    progress = 0
    last_progress = ""
    others: list[str] = []
    other_seen: set[str] = set()
    other_dupes = 0
    summary: list[str] = []
    summary_seen: set[str] = set()

    def close() -> None:
        nonlocal current
        if current is None:
            return
        key = (current.severity, current.key)
        existing = by_key.get(key)
        if existing is not None:
            existing.count += 1
        else:
            by_key[key] = current
            blocks.append(current)
        current = None

    for raw in lines:
        deadline.check()
        line = raw.rstrip()
        if not line.strip():
            continue
        if _RE_COMPILE_SUMMARY.search(line):
            close()
            pending.clear()
            if line not in summary_seen:
                summary_seen.add(line)
                summary.append(_clip(line))
            continue
        header = _diag_header(line)
        if header is not None:
            severity, key = header
            if severity in {"note", "remark"} and current is not None:
                current.lines.append(_clip(line))
                continue
            close()
            current = _Block(severity, key, _clip(line), [*pending, _clip(line)])
            pending = []
            continue
        if _RE_CONTEXT.match(line):
            close()
            pending.append(_clip(line))
            continue
        if _RE_PROGRESS.match(line):
            close()
            progress += 1
            last_progress = line
            continue
        if _RE_CONTINUATION.match(line):
            if current is not None:
                current.lines.append(_clip(line))
            elif pending:
                pending.append(_clip(line))
            else:
                others.append(_clip(line))
            continue
        close()
        if pending:  # 上下文后面没跟诊断：当普通输出处理
            others.extend(pending)
            pending = []
        if line in other_seen:
            other_dupes += 1
            continue
        other_seen.add(line)
        others.append(_clip(line))
    close()
    others.extend(pending)

    errors = [block for block in blocks if block.severity == "error"]
    warnings = [block for block in blocks if block.severity == "warning"]
    notes = [block for block in blocks if block.severity not in {"error", "warning"}]
    error_total = sum(block.count for block in errors)
    warning_total = sum(block.count for block in warnings)

    out = [
        f"[compile-log 摘要] error {error_total} 处（不同 {len(errors)} 类），"
        f"warning {warning_total} 处（不同 {len(warnings)} 类），进度行 {progress} 行已折叠"
    ]
    if errors:
        first = errors[0]
        out.append("== 首个错误（完整诊断）==")
        out.extend(first.rendered(_MAX_FIRST_ERROR_LINES, _MAX_FIRST_ERROR_LINES // 2))
        rest = errors[1:_MAX_DISTINCT_ERRORS]
        if rest:
            out.append("== 其他错误 ==")
            for block in rest:
                out.extend(block.rendered(_MAX_OTHER_ERROR_LINES, _MAX_OTHER_ERROR_LINES - 4))
        if len(errors) > _MAX_DISTINCT_ERRORS:
            out.append(f"…另有 {len(errors) - _MAX_DISTINCT_ERRORS} 类错误未列出…")
    if warnings:
        out.append("== 警告（按类去重）==")
        for block in warnings[:_MAX_DISTINCT_WARNINGS]:
            out.append(_with_count(_clip(block.header), block.count))
        if len(warnings) > _MAX_DISTINCT_WARNINGS:
            rest_count = sum(block.count for block in warnings[_MAX_DISTINCT_WARNINGS:])
            rest_kinds = len(warnings) - _MAX_DISTINCT_WARNINGS
            out.append(f"…另有 {rest_kinds} 类 warning（{rest_count} 处）未列出…")
    if notes:
        out.append("== 其他诊断 ==")
        out.extend(_with_count(_clip(block.header), block.count) for block in notes[:10])
    if others:
        out.append("== 其他输出 ==")
        out.extend(_head_tail_lines(others, _MAX_OTHER_LINES))
        if other_dupes:
            out.append(f"（另有 {other_dupes} 行重复输出已省略）")
    if last_progress:
        out.append(f"[进度行 {progress} 行已折叠；最后一行：{_clip(last_progress)}]")
    if summary:
        out.append("== 结尾摘要 ==")
        out.extend(_head_tail_lines(summary, _MAX_SUMMARY_LINES))
    return out


# ---------------------------------------------------------------------------
# test-output
# ---------------------------------------------------------------------------

_RE_PYTEST_BANNER = re.compile(r"^=+ (?P<title>.+?) =+$")
_RE_PYTEST_CASE = re.compile(r"^_{3,} (?P<name>.+?) _{3,}$")
_RE_PYTEST_CAPTURED = re.compile(r"^-{3,} (?:Captured|captured) .+ -{3,}$")
_RE_PYTEST_PROGRESS = re.compile(r"^\S+\.py\s+[.FEsxXp]+\s*(?:\[\s*\d+%\])?$")
_RE_PYTEST_RESULT = re.compile(
    r"\b(?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)|"
    r"no tests ran)\b.* in [\d.]+s"
)
_RE_GTEST_RUN = re.compile(r"^\[ RUN +\] (?P<name>\S+)")
_RE_GTEST_OK = re.compile(r"^\[ +(?:OK|SKIPPED) +\] ")
_RE_GTEST_FAILED = re.compile(r"^\[  FAILED  \] ")
_RE_GTEST_SUMMARY = re.compile(r"^\[(?:=+|  PASSED  |-{10})\]|^\s*\d+ FAILED TESTS?|^  YOU HAVE")
_RE_CTEST_CASE = re.compile(r"^\s*\d+/\d+ Test +#\d+: (?P<name>\S+) .*?(?P<status>\*{3}\w+|Passed)")
_RE_CTEST_SUMMARY = re.compile(
    r"(\d+% tests passed|^The following tests FAILED:|^Total Test time|^Errors while running "
    r"CTest|^Test project )"
)
_RE_TEST_ERRORISH = re.compile(
    r"(?i)(traceback|error|exception|assert|fail|panic|segmentation fault|abort|timeout)"
)

_MAX_FAILURES = 10
_MAX_FAILURE_LINES = 50
_MAX_CAPTURED_LINES = 10
_MAX_TEST_SUMMARY = 100
_MAX_GTEST_FAILURE_LINES = 30


def _pack_test(lines: list[str], deadline: _Deadline) -> list[str]:
    out: list[str] = []
    section = "header"  # header / failures / summary / warnings / other
    failures: list[list[str]] = []
    failure: list[str] | None = None
    failures_skipped = 0
    captured_left = -1  # >=0 表示正在 Captured 段内，剩余可保留行数
    captured_omitted = 0
    summary_kept = 0
    warnings_lines = 0
    progress = 0
    progress_marks = Counter[str]()
    gtest_buffer: list[str] | None = None
    gtest_passed = 0
    ctest_passed = 0
    others: list[str] = []

    def flush_failure() -> None:
        nonlocal failure, captured_left, captured_omitted
        if failure is not None:
            if captured_omitted:
                failure.append(f"（Captured 输出另有 {captured_omitted} 行已省略）")
            failures.append(_cap_block(failure, _MAX_FAILURE_LINES, head=15))
        failure = None
        captured_left = -1
        captured_omitted = 0

    for raw in lines:
        deadline.check()
        line = raw.rstrip()
        # ---- GoogleTest ----
        if _RE_GTEST_RUN.match(line):
            gtest_buffer = []
            continue
        if _RE_GTEST_OK.match(line):
            gtest_buffer = None
            gtest_passed += 1
            continue
        if _RE_GTEST_FAILED.match(line):
            if gtest_buffer:
                out.extend(_cap_block(gtest_buffer, _MAX_GTEST_FAILURE_LINES, head=20))
            gtest_buffer = None
            out.append(_clip(line))
            continue
        if _RE_GTEST_SUMMARY.match(line):
            if not line.startswith("[----------]") or "Global" in line:
                out.append(_clip(line))
            continue
        if gtest_buffer is not None:
            gtest_buffer.append(_clip(line))
            continue
        # ---- CTest ----
        ctest = _RE_CTEST_CASE.match(line)
        if ctest:
            if ctest.group("status") == "Passed":
                ctest_passed += 1
            else:
                out.append(_clip(line))
            continue
        if _RE_CTEST_SUMMARY.search(line):
            section = "ctest-summary" if "FAILED" in line else section
            out.append(_clip(line))
            continue
        # ---- pytest ----
        banner = _RE_PYTEST_BANNER.match(line)
        if banner:
            flush_failure()
            title = banner.group("title").lower()
            if title in {"failures", "errors"}:
                section = "failures"
                out.append(line)
            elif "short test summary" in title:
                section = "summary"
                out.append(line)
            elif "warnings summary" in title:
                section = "warnings"
            elif _RE_PYTEST_RESULT.search(line) or "no tests ran" in title:
                section = "other"
                out.append(line)
            else:
                section = "header"
                out.append(_clip(line))
            continue
        if section == "failures":
            case = _RE_PYTEST_CASE.match(line)
            if case:
                flush_failure()
                if len(failures) < _MAX_FAILURES:
                    failure = [line]
                else:
                    failures_skipped += 1
                continue
            if failure is None:
                continue
            if _RE_PYTEST_CAPTURED.match(line):
                captured_left = _MAX_CAPTURED_LINES
                failure.append(line)
                continue
            if captured_left == 0:
                captured_omitted += 1
                continue
            if captured_left > 0:
                captured_left -= 1
            failure.append(_clip(line))
            continue
        if section == "summary":
            if summary_kept < _MAX_TEST_SUMMARY:
                out.append(_clip(line))
            summary_kept += 1
            continue
        if section == "warnings":
            warnings_lines += 1
            continue
        if section == "ctest-summary" and line.strip():
            out.append(_clip(line))
            continue
        if _RE_PYTEST_PROGRESS.match(line):
            progress += 1
            for mark in "FEsxX":
                progress_marks[mark] += line.split(" ", 1)[-1].count(mark)
            continue
        if not line.strip():
            continue
        if section == "header" and line.startswith(
            ("platform ", "rootdir", "collected", "configfile")
        ):
            out.append(_clip(line))
            continue
        if _RE_TEST_ERRORISH.search(line) or _RE_PYTEST_RESULT.search(line):
            out.append(_clip(line))
            continue
        others.append(_clip(line))
    flush_failure()
    if gtest_buffer:  # 用例中途崩溃，没有 OK/FAILED 行
        out.append("== 未结束的用例输出（可能崩溃）==")
        out.extend(_cap_block(gtest_buffer, _MAX_GTEST_FAILURE_LINES, head=10))

    result = ["[test-output 摘要]"]
    folded = []
    if progress:
        marks = "，".join(f"{mark}={count}" for mark, count in progress_marks.items() if count)
        folded.append(f"pytest 进度行 {progress} 行" + (f"（{marks}）" if marks else ""))
    if gtest_passed:
        folded.append(f"GoogleTest 通过用例 {gtest_passed} 个")
    if ctest_passed:
        folded.append(f"CTest 通过用例 {ctest_passed} 个")
    if warnings_lines:
        folded.append(f"warnings summary {warnings_lines} 行")
    if folded:
        result.append("已折叠：" + "；".join(folded))
    # 失败回溯插在 FAILURES 横幅之后
    inserted = False
    for line in out:
        result.append(line)
        if (
            not inserted
            and _RE_PYTEST_BANNER.match(line)
            and line.strip("= ").lower()
            in {
                "failures",
                "errors",
            }
        ):
            for block in failures:
                result.extend(block)
            if failures_skipped:
                result.append(f"…另有 {failures_skipped} 个失败用例的回溯未列出…")
            inserted = True
    if not inserted and failures:
        for block in failures:
            result.extend(block)
    if summary_kept > _MAX_TEST_SUMMARY:
        result.append(f"…short test summary 另有 {summary_kept - _MAX_TEST_SUMMARY} 行…")
    if others:
        result.append("== 其他输出 ==")
        result.extend(_head_tail_lines(others, 30))
    return result


# ---------------------------------------------------------------------------
# media-log
# ---------------------------------------------------------------------------

_RE_TOPOLOGY = re.compile(
    r"^\s*(?:Input #\d+|Output #\d+|Stream #\d+|Duration: |Stream mapping:|Press \[q\]|"
    r"\S.* -> #\d+:\d+)"
)
_RE_MEDIA_PROGRESS = re.compile(
    r"^\s*(?:frame=\s*\d+.*\bfps=|size=\s*\S+\s+time=|\[\w+ @ 0x[0-9a-f]+\]\s*frame=)"
)
_RE_PROG_FRAME = re.compile(r"\bframe=\s*(\d+)")
_RE_PROG_FPS = re.compile(r"\bfps=\s*(\d+(?:\.\d+)?)")
_RE_PROG_TIME = re.compile(r"\btime=\s*([0-9:.]+)")
_RE_MEDIA_CPP_LOC = re.compile(r"(?:\.\./)+[^\s,]+:\d+,?")
_RE_MEDIA_LOW_LEVEL = re.compile(r"\b(?:DEBUG|INFO)\b")
_RE_MEDIA_PAIR_TAIL = re.compile(r"\s*(?:\.\.\.|successfully!?)\s*$", re.IGNORECASE)
_RE_HTTP_BAD_STATUS = re.compile(r"<==:\s*(?:GET|POST|PUT|DELETE|PATCH)\s+(?:[45]\d\d)\b")
_RE_JSON_BAD_CODE = re.compile(r'"code"\s*:\s*(?!0(?:\D|$))(-?\d+)')
_RE_JSON_BAD_STATUS = re.compile(r'"status"\s*:\s*"[^"]*(?:ERROR|FAIL)[^"]*"', re.IGNORECASE)
_RE_JSON_START = re.compile(r'\{\s*"|\[\s*(?:\{|"|-?\d|true|false|null|\])')
_RE_JSON_KV_FALLBACK = re.compile(
    r'"(action|code|message|msg|info|task_id|taskId|uuid|id|url|status|state)"\s*:\s*'
    r'("(?:[^"\\]|\\.){0,60}"|-?\d+|true|false|null)'
)
_JSON_KEYS = (
    "id",
    "uuid",
    "taskid",
    "task_id",
    "task",
    "jobid",
    "job_id",
    "deviceid",
    "device_id",
    "channel",
    "action",
    "method",
    "uri",
    "plugin",
    "info",
    "detail",
    "status",
    "state",
    "code",
    "errcode",
    "error",
    "err",
    "msg",
    "message",
    "reason",
    "result",
    "type",
    "name",
    "stream",
    "url",
    "local_ip",
    "port",
    "codec",
    "width",
    "height",
    "fps",
    "bitrate",
)
_MAX_JSON_LINE = 300
_MAX_UUIDS = 20
_MAX_ENTRY_UUIDS = 8


def _compress_json_line(line: str) -> str:
    """一行里嵌着大 JSON 时压成关键字段；解析失败时提取关键字段或截断。"""
    if len(line) <= _MAX_JSON_LINE:
        return line
    match = _RE_JSON_START.search(line)
    if match is None:
        return _clip(line, _MAX_JSON_LINE)
    start = match.start()
    end = max(line.rfind("}"), line.rfind("]"))
    if end <= start:
        return _clip(line, _MAX_JSON_LINE)
    raw_json = line[start : end + 1]
    try:
        data = json.loads(raw_json)
    except ValueError:
        seen_keys: set[str] = set()
        picked: list[str] = []
        for k, v in _RE_JSON_KV_FALLBACK.findall(raw_json):
            if k in seen_keys:
                continue
            seen_keys.add(k)
            picked.append(f"{k}={v}")
            if len(picked) >= 10:
                break
        if picked:
            return f"{line[:start]}[JSON~ {{{', '.join(picked)}}}]"
        return _clip(line, _MAX_JSON_LINE)
    if isinstance(data, list):
        first = data[0] if data else None
        inner = _json_key_fields(first) if isinstance(first, dict) else ""
        summary = f"[JSON 数组 {len(data)} 项" + (f"，首项 {inner}" if inner else "") + "]"
    elif isinstance(data, dict):
        summary = f"[JSON {_json_key_fields(data)}]"
    else:
        return _clip(line, _MAX_JSON_LINE)
    return f"{line[:start]}{summary}{_clip(line[end + 1 :], 80)}"


def _json_key_fields(data: dict[object, object]) -> str:
    picked: list[str] = []
    for key, value in data.items():
        lk = str(key).lower()
        if lk in _JSON_KEYS and not isinstance(value, (dict, list)):
            picked.append(f"{key}={_clip(str(value), 80)}")
        elif isinstance(value, list) and lk in {
            "task_array",
            "input_array",
            "output_array",
            "inputs",
            "outputs",
            "tasks",
        }:
            picked.append(f"{key}[{len(value)}]")
        if len(picked) >= 12:
            break
    rest = len(data) - len(picked)
    text = ", ".join(picked) if picked else "无关键字段"
    return f"{{{text}}}" + (f" (+{rest} 个字段)" if rest > 0 else "")


def _media_template(line: str, *, important: bool) -> str:
    """2050/媒体日志语义模板：归一化时间戳、序号、线程号、UUID 及 DEBUG/INFO 成对差异。"""
    normalized = line
    if not important:
        # 2050 同一事件常紧挨着打 DEBUG(cpp:81 ... ) + INFO(cpp:99 ... successfully!)，合并为一条
        normalized = _RE_MEDIA_CPP_LOC.sub("<LOC>", normalized)
        normalized = _RE_MEDIA_LOW_LEVEL.sub("<LVL>", normalized)
        normalized = _RE_MEDIA_PAIR_TAIL.sub("", normalized)
    return normalize_template(normalized)


def _extract_time_label(line: str) -> str | None:
    m = _RE_TIME.search(line)
    if m is None:
        return None
    return m.group(0)[:8]


class _Entry:
    """折叠后的一行：文本、模板、出现次数、首末时间窗与涉及任务 UUID。"""

    __slots__ = ("count", "first_ts", "important", "last_ts", "template", "text", "uuids")

    def __init__(
        self,
        text: str,
        template: str | None,
        *,
        important: bool = False,
        ts: str | None = None,
        uuids: list[str] | None = None,
    ) -> None:
        self.text = text
        self.template = template
        self.important = important
        self.count = 1
        self.first_ts = ts
        self.last_ts = ts
        self.uuids: dict[str, None] = {}
        if uuids:
            for u in uuids[:_MAX_ENTRY_UUIDS]:
                self.uuids.setdefault(u.lower()[:8], None)

    def absorb(self, *, ts: str | None = None, uuids: list[str] | None = None) -> None:
        self.count += 1
        if ts is not None:
            if self.first_ts is None:
                self.first_ts = ts
            self.last_ts = ts
        if uuids and len(self.uuids) < _MAX_ENTRY_UUIDS:
            for u in uuids:
                if len(self.uuids) >= _MAX_ENTRY_UUIDS:
                    break
                self.uuids.setdefault(u.lower()[:8], None)

    def render(self, *, rich: bool = False) -> str:
        base = _with_count(self.text, self.count)
        if not rich or self.count <= 1:
            return base
        notes: list[str] = []
        if self.first_ts and self.last_ts and self.first_ts != self.last_ts:
            notes.append(f"{self.first_ts}→{self.last_ts}")
        if len(self.uuids) > 1:
            sample = ", ".join(list(self.uuids)[:4])
            suffix = "…" if len(self.uuids) > 4 else ""
            notes.append(f"任务 {len(self.uuids)} 个: {sample}{suffix}")
        return f"{base} [{' | '.join(notes)}]" if notes else base


def _pack_media(lines: list[str], deadline: _Deadline) -> list[str]:
    entries: list[_Entry] = []
    index_of: dict[str, _Entry] = {}
    topo_of: dict[str, _Entry] = {}
    topology = 0
    progress = 0
    last_progress = ""
    first_frame: int | None = None
    last_frame: int | None = None
    first_ptime: str | None = None
    last_ptime: str | None = None
    min_fps: float | None = None
    max_fps: float | None = None
    uuids: dict[str, None] = {}
    level_counts = Counter[str]()
    for raw in lines:
        deadline.check()
        line = raw.rstrip()
        if not line.strip():
            continue
        if _RE_MEDIA_PROGRESS.match(line):
            progress += 1
            last_progress = line.strip()
            fm = _RE_PROG_FRAME.search(line)
            if fm:
                fv = int(fm.group(1))
                first_frame = fv if first_frame is None else first_frame
                last_frame = fv
            fps_m = _RE_PROG_FPS.search(line)
            if fps_m:
                fps_v = float(fps_m.group(1))
                min_fps = fps_v if min_fps is None else min(min_fps, fps_v)
                max_fps = fps_v if max_fps is None else max(max_fps, fps_v)
            tm = _RE_PROG_TIME.search(line)
            if tm:
                first_ptime = tm.group(1) if first_ptime is None else first_ptime
                last_ptime = tm.group(1)
            continue
        ts = _extract_time_label(line)
        line_uuids = _RE_UUID.findall(line)
        if _RE_TOPOLOGY.match(line):
            topology += 1
            tkey = normalize_template(line)
            existing_topo = topo_of.get(tkey)
            if existing_topo is not None:
                existing_topo.absorb(ts=ts, uuids=line_uuids)
                continue
            topo_entry = _Entry(_clip(line), tkey, important=True, ts=ts, uuids=line_uuids)
            topo_of[tkey] = topo_entry
            entries.append(topo_entry)
            continue
        compressed = _compress_json_line(line)
        http_bad = bool(_RE_HTTP_BAD_STATUS.search(line))
        json_bad = bool(_RE_JSON_BAD_CODE.search(line)) and "POST /c804/alarm" not in line
        nested_bad = bool(_RE_JSON_BAD_STATUS.search(line))
        if nested_bad and "RUN_ERROR" not in compressed and "ERROR" not in compressed.upper():
            bad_m = _RE_JSON_BAD_STATUS.search(line)
            if bad_m is not None:
                compressed = f"{compressed} [!{bad_m.group(0)}]"
        important = bool(_RE_IMPORTANT.search(line)) or http_bad or json_bad or nested_bad
        warn = not important and bool(_RE_WARN.search(line))
        if important or warn:
            level_counts["error" if important else "warn"] += 1
            for uuid in line_uuids:
                if len(uuids) < _MAX_UUIDS * 5:
                    uuids.setdefault(uuid.lower(), None)
        template = _media_template(compressed, important=important or warn)
        existing = index_of.get(template)
        if existing is not None:
            # 同一语义模板先遇到 DEBUG 后遇到 INFO 时，保留信息更完整的 INFO 文案
            if (
                not existing.important
                and " DEBUG " in existing.text
                and " INFO " in compressed
            ):
                existing.text = _clip(compressed)
            existing.absorb(ts=ts, uuids=line_uuids)
            continue
        entry = _Entry(
            _clip(compressed),
            template,
            important=important or warn,
            ts=ts,
            uuids=line_uuids,
        )
        index_of[template] = entry
        entries.append(entry)

    total_templates = len(index_of)
    out = [
        f"[media-log 摘要] 流拓扑 {topology} 行（去重 {len(topo_of)} 类）；"
        f"ERROR {level_counts['error']} 行、WARN {level_counts['warn']} 行；"
        f"不同模板 {total_templates} 类；进度行 {progress} 行已折叠"
    ]
    normal = [entry for entry in entries if not entry.important]
    keep_normal = {
        id(entry) for entry in (normal if len(normal) <= 60 else normal[:30] + normal[-30:])
    }
    dropped = len(normal) - len(keep_normal)
    out.extend(
        entry.render(rich=True) for entry in entries if entry.important or id(entry) in keep_normal
    )
    if dropped:
        # 没列出的普通模板里，挑出现次数最多的几类（高频刷屏）给出计数
        hidden = [entry for entry in normal if id(entry) not in keep_normal]
        hidden.sort(key=lambda entry: entry.count, reverse=True)
        out.append(f"== 另有 {dropped} 类普通日志模板未列出，其中最频繁的 ==")
        out.extend(f"×{entry.count}  {entry.text}" for entry in hidden[:10])
    if uuids:
        shown = list(uuids)[:_MAX_UUIDS]
        more = len(uuids) - len(shown)
        out.append(
            "受影响任务 UUID：" + ", ".join(shown) + (f" 等 {len(uuids)} 个" if more else "")
        )
    if last_progress:
        span_parts: list[str] = []
        if first_frame is not None and last_frame is not None and first_frame != last_frame:
            span_parts.append(f"帧 {first_frame}→{last_frame}")
        if first_ptime and last_ptime and first_ptime != last_ptime:
            span_parts.append(f"time {first_ptime}→{last_ptime}")
        if min_fps is not None and max_fps is not None:
            fps_text = f"{min_fps:g}" if min_fps == max_fps else f"{min_fps:g}..{max_fps:g}"
            span_parts.append(f"fps {fps_text}")
        span = f"（{'，'.join(span_parts)}）" if span_parts else ""
        out.append(f"[进度行 {progress} 行已折叠{span}；最后一行：{_clip(last_progress)}]")
    return out


# ---------------------------------------------------------------------------
# generic-log-fold
# ---------------------------------------------------------------------------

_RE_TRACEBACK_START = re.compile(
    r"^(?:Traceback \(most recent call last\):|panic: |goroutine \d+ \[)"
)
_MAX_REPEAT_NORMAL = 3  # 普通模板最多原样保留几次（不连续出现时）
_MAX_REPEAT_IMPORTANT = 5  # ERROR/FATAL 模板最多原样保留几次


def _pack_generic(lines: list[str], deadline: _Deadline) -> list[str]:
    entries: list[_Entry] = []
    seen = Counter[str]()
    suppressed = Counter[str]()
    suppressed_example: dict[str, str] = {}
    prev_template: str | None = None
    in_traceback = False
    for raw in lines:
        deadline.check()
        line = raw.rstrip()
        if _RE_TRACEBACK_START.match(line):
            in_traceback = True
            entries.append(_Entry(_clip(line), None))
            prev_template = None
            continue
        if in_traceback:
            if line.startswith((" ", "\t")) or not line.strip():
                entries.append(_Entry(_clip(line), None))  # 回溯帧原样保留
                continue
            in_traceback = False
            entries.append(_Entry(_clip(line), None))  # 异常行
            prev_template = None
            continue
        compressed = _compress_json_line(line)
        ts = _extract_time_label(line)
        template = normalize_template(compressed)
        if template == prev_template and entries:
            entries[-1].absorb(ts=ts)
            continue
        seen[template] += 1
        important = bool(_RE_IMPORTANT.search(line))
        cap = _MAX_REPEAT_IMPORTANT if important else _MAX_REPEAT_NORMAL
        if seen[template] > cap:
            suppressed[template] += 1
            suppressed_example.setdefault(template, compressed)
            prev_template = None
            continue
        entries.append(_Entry(_clip(compressed), template, ts=ts))
        prev_template = template

    out = [
        f"[generic-log-fold 摘要] 不同模板 {len(seen)} 类；连续重复已合并为 (×N)，"
        "同一模板多次出现只保留前几次"
    ]
    out.extend(entry.render(rich=True) for entry in entries)
    if suppressed:
        out.append("== 折叠统计（后续重复出现已省略）==")
        for template, count in suppressed.most_common(15):
            out.append(f"×{count}  {_clip(suppressed_example[template], 200)}")
        if len(suppressed) > 15:
            out.append(f"…另有 {len(suppressed) - 15} 类模板的重复行已省略…")
    return out


_PACKS: dict[str, Callable[[list[str], _Deadline], list[str]]] = {
    PACK_COMPILE: _pack_compile,
    PACK_TEST: _pack_test,
    PACK_MEDIA: _pack_media,
    PACK_GENERIC: _pack_generic,
}


def _count_lines(text: str) -> int:
    return len(text.splitlines())


def compact_output(
    text: str,
    *,
    command: str | None = None,
    budget: int = DEFAULT_BUDGET_CHARS,
    threshold_chars: int = COMPACT_THRESHOLD_CHARS,
    threshold_lines: int = COMPACT_THRESHOLD_LINES,
    time_budget: float = DEFAULT_TIME_BUDGET,
    pack: str | None = None,
) -> FilterResult:
    """精简一段命令输出。

    ``pack`` 可以强制指定规则包（测试/调试用）；默认按 ``command`` 与内容自动选择。
    """
    redacted = redact(text)
    original_chars = len(text)
    lines = redacted.splitlines()
    original_lines = len(lines)
    if len(redacted) <= threshold_chars and original_lines <= threshold_lines:
        return FilterResult(redacted, None, original_chars, original_lines)

    reason: str | None = None
    try:
        name = pack if pack is not None else detect_pack(command, redacted)
        # 行数很少的通用输出（如 Python 紧凑对比汇总）不要按日志模板压扁字段
        if pack is None and name == PACK_GENERIC and original_lines <= _GENERIC_SKIP_MAX_LINES:
            if len(redacted) <= budget:
                return FilterResult(redacted, None, original_chars, original_lines)
            truncated, omitted = head_tail(redacted, budget)
            return FilterResult(
                truncated,
                PACK_HEAD_TAIL,
                original_chars,
                original_lines,
                omitted_lines=omitted,
            )
        if name == PACK_HEAD_TAIL:
            eff_chars = (
                max(threshold_chars, min(budget, INSPECT_THRESHOLD_CHARS))
                if pack is None and _is_inspect_command(command)
                else threshold_chars
            )
            eff_lines = (
                max(threshold_lines, INSPECT_THRESHOLD_LINES)
                if pack is None and _is_inspect_command(command)
                else threshold_lines
            )
            if len(redacted) <= eff_chars and original_lines <= eff_lines:
                return FilterResult(redacted, None, original_chars, original_lines)
            if len(redacted) <= budget:
                return FilterResult(redacted, None, original_chars, original_lines)
            truncated, omitted = head_tail(redacted, budget)
            return FilterResult(
                truncated,
                PACK_HEAD_TAIL,
                original_chars,
                original_lines,
                omitted_lines=omitted,
            )
        packer = _PACKS[name]
        out = packer(lines, _Deadline(time_budget))
        compacted = "\n".join(out)
        if len(compacted) >= len(redacted) and len(redacted) <= budget:
            # 精简没有效果且原文不超预算：原样返回，不必留底
            return FilterResult(redacted, None, original_chars, original_lines)
        kept = len(out)
        if len(compacted) > budget:
            compacted, _ = _trim_preserving_errors(compacted, budget)
            reason = "规则包输出超预算，优先保留报错上下文后取开头 + 结尾"
            kept = _count_lines(compacted)
        return FilterResult(
            compacted,
            name,
            original_chars,
            original_lines,
            omitted_lines=max(original_lines - kept, 0),
            fallback_reason=reason,
        )
    except _BudgetExceeded:
        reason = "规则包超时，回退开头 + 结尾"
    except Exception as exc:  # 精简失败绝不能影响工具结果
        reason = f"规则包异常（{type(exc).__name__}），回退开头 + 结尾"
    fallback, omitted = head_tail(redacted, budget)
    return FilterResult(
        fallback,
        PACK_HEAD_TAIL,
        original_chars,
        original_lines,
        omitted_lines=omitted,
        fallback_reason=reason,
    )
