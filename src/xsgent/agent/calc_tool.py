"""calculate 工具：确定性计算，不让模型“心算”。

用 Python ``ast`` 解析表达式，只允许白名单里的节点、函数和常量，不执行任意代码、
不访问属性、不导入模块。支持：

- 整数（任意精度）、浮点、按位运算与移位；整数结果附带十六进制/二进制；
- ``exact=True``：小数字面量按 ``Fraction`` 精确计算（0.1 + 0.2 == 3/10），除法得到分数；
- ``math`` 里的常用函数与常量；
- 日期时间：``date("2026-12-21")``、``datetime("2026-12-21 08:00")``、``today()``、``now()``、
  ``days(n)`` / ``hours(n)`` / ``minutes(n)`` / ``seconds(n)``，可以相减得到间隔、加减间隔；
- 音视频时间戳：``pts_to_seconds`` / ``seconds_to_pts`` / ``rescale``（等价 av_rescale_q）、
  SMPTE 时间码 ``timecode`` / ``to_timecode``（支持 29.97/59.94 丢帧）、
  码率/文件大小/时长互算 ``bitrate`` / ``filesize`` / ``duration``，结果尽量用分数精确表示。

防滥用：指数、移位、阶乘、组合数有上限，结果文本有长度上限。
"""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any

from pydantic import BaseModel, Field

from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry

MAX_EXPRESSION_CHARS = 2000
MAX_POW_EXPONENT = 100_000
MAX_POW_RESULT_BITS = 1_000_000
MAX_SHIFT = 100_000
MAX_FACTORIAL = 5000
MAX_RESULT_CHARS = 5000
MAX_NODES = 500


class CalculateArgs(BaseModel):
    """精确计算一个表达式。"""

    expression: str = Field(
        description=(
            "Python 风格表达式，例如 '2**64 - 1'、'(0x1F << 4) | 3'、'sqrt(2) * pi'、"
            "'comb(52, 5)'、'date(\"2026-12-31\") - today()'、'now() + hours(36)'、"
            "'pts_to_seconds(183003, \"1/90000\")'、'timecode(\"00:10:00;00\", 29.97)'"
        )
    )
    exact: bool = Field(
        default=False,
        description="true 时小数按分数精确计算（避免浮点误差），结果给出分数与小数近似",
    )


def _to_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise ToolError(f"日期格式不对：{text!r}，请用 YYYY-MM-DD") from exc


def _to_datetime(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise ToolError(f"时间格式不对：{text!r}，请用 YYYY-MM-DD HH:MM[:SS]") from exc


def _factorial(n: Any) -> int:
    if not isinstance(n, int) or n < 0:
        raise ToolError("factorial 只接受非负整数")
    if n > MAX_FACTORIAL:
        raise ToolError(f"factorial 参数过大（上限 {MAX_FACTORIAL}）")
    return math.factorial(n)


def _guard_comb(fn: Callable[..., int]) -> Callable[..., int]:
    def wrapper(n: Any, k: Any = None) -> int:
        if isinstance(n, int) and n > 100_000:
            raise ToolError("comb / perm 参数过大（上限 100000）")
        return fn(n) if k is None else fn(n, k)

    return wrapper


def _round(value: Any, digits: Any = None) -> Any:
    return round(value) if digits is None else round(value, digits)


# ---- 音视频时间戳 ----------------------------------------------------------

# 常见 NTSC 帧率的小数写法 → 精确分数（29.97 实际是 30000/1001）
_NTSC_RATES = {
    "23.976": Fraction(24000, 1001),
    "23.98": Fraction(24000, 1001),
    "29.97": Fraction(30000, 1001),
    "47.952": Fraction(48000, 1001),
    "59.94": Fraction(60000, 1001),
    "119.88": Fraction(120000, 1001),
}


def _exact_number(value: Any, what: str) -> Fraction:
    """把 int / Fraction / float / 数字字符串转成精确分数；float 按其最短十进制写法转换。"""
    if isinstance(value, bool):
        raise ToolError(f"{what} 必须是数字")
    if isinstance(value, int | Fraction):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ToolError(f"{what} 必须是有限数字")
        return Fraction(repr(value))
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError) as exc:
            raise ToolError(f"{what} 不是合法数字：{value!r}") from exc
    raise ToolError(f"{what} 必须是数字，收到 {type(value).__name__}")


def _rational(value: Any, what: str = "time_base") -> Fraction:
    """解析 timebase / 帧率：'1/90000'、'90000:1'、fraction(1, 90000)、[1, 90000] 或数字。"""
    if isinstance(value, list):
        if len(value) != 2:
            raise ToolError(f"{what} 写成列表时需要 [分子, 分母]")
        num, den = (_exact_number(v, what) for v in value)
        if den == 0:
            raise ToolError(f"{what} 分母不能为 0")
        result = num / den
    elif isinstance(value, str):
        text = value.strip().replace(":", "/")
        try:
            result = Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise ToolError(f"{what} 格式不对：{value!r}，例如 '1/90000'") from exc
    else:
        result = _exact_number(value, what)
    if result <= 0:
        raise ToolError(f"{what} 必须为正数")
    return result


def _frame_rate(value: Any) -> Fraction:
    """帧率：29.97 / 59.94 等 NTSC 小数写法按 N*1000/1001 处理，其余精确转换。"""
    if isinstance(value, float | str):
        key = str(value).strip()
        if key in _NTSC_RATES:
            return _NTSC_RATES[key]
    return _rational(value, "fps")


def _round_near_inf(value: Fraction) -> int:
    """四舍五入到最近整数，恰好一半时远离零（av_rescale_q 的 AV_ROUND_NEAR_INF）。"""
    floor = math.floor(abs(value) + Fraction(1, 2))
    return floor if value >= 0 else -floor


def _pts_to_seconds(pts: Any, time_base: Any) -> Fraction:
    """pts × timebase，精确分数秒。"""
    return _exact_number(pts, "pts") * _rational(time_base)


def _seconds_to_pts(seconds: Any, time_base: Any) -> int:
    """秒 → pts：seconds / timebase，按 av_rescale_q 规则取整（最近，半数远离零）。"""
    return _round_near_inf(_exact_number(seconds, "seconds") / _rational(time_base))


def _rescale(value: Any, from_tb: Any, to_tb: Any) -> int:
    """等价 av_rescale_q(value, from_tb, to_tb)：整数精确计算后按最近、半数远离零取整。"""
    src = _rational(from_tb, "from_tb")
    dst = _rational(to_tb, "to_tb")
    return _round_near_inf(_exact_number(value, "value") * src / dst)


def _drop_frames(nominal: int) -> int:
    """丢帧时间码每分钟丢掉的帧号数：30 → 2，60 → 4（第 10 的倍数分钟不丢）。"""
    if nominal % 30 != 0:
        raise ToolError("丢帧时间码只用于 29.97 / 59.94 一类的 NTSC 帧率")
    return nominal // 15


def _timecode(text: Any, fps: Any) -> Fraction:
    """SMPTE 时间码 'HH:MM:SS:FF' → 精确秒数；帧前的分隔符为 ';' 时按丢帧时间码计算。"""
    if not isinstance(text, str):
        raise ToolError("timecode 的第一个参数是 'HH:MM:SS:FF' 字符串")
    rate = _frame_rate(fps)
    nominal = round(rate)
    source = text.strip()
    drop = ";" in source
    parts = source.replace(";", ":").split(":")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        raise ToolError(f"时间码格式不对：{text!r}，应为 HH:MM:SS:FF（丢帧用 HH:MM:SS;FF）")
    hours, minutes, secs, frames = (int(p) for p in parts)
    if minutes >= 60 or secs >= 60 or frames >= nominal:
        raise ToolError(f"时间码越界：{text!r}（分、秒 < 60，帧 < {nominal}）")
    number = ((hours * 60 + minutes) * 60 + secs) * nominal + frames
    if drop:
        dropped = _drop_frames(nominal)
        if secs == 0 and minutes % 10 != 0 and frames < dropped:
            raise ToolError(f"丢帧时间码 {text!r} 不存在（该分钟的前 {dropped} 个帧号被跳过）")
        total_minutes = hours * 60 + minutes
        number -= dropped * (total_minutes - total_minutes // 10)
    return number / rate


def _to_timecode(seconds: Any, fps: Any, drop: Any = False) -> str:
    """秒数 → SMPTE 时间码（帧号四舍五入）；drop=True 时输出丢帧时间码 HH:MM:SS;FF。"""
    rate = _frame_rate(fps)
    nominal = round(rate)
    value = _exact_number(seconds, "seconds")
    if value < 0:
        raise ToolError("to_timecode 不支持负数时间")
    number = _round_near_inf(value * rate)
    separator = ":"
    if drop:
        dropped = _drop_frames(nominal)
        per_minute = nominal * 60 - dropped
        per_ten_minutes = nominal * 600 - dropped * 9
        tens, rest = divmod(number, per_ten_minutes)
        number += dropped * 9 * tens
        if rest > dropped:
            number += dropped * ((rest - dropped) // per_minute)
        separator = ";"
    frames = number % nominal
    total_secs = number // nominal
    hours, rest_secs = divmod(total_secs, 3600)
    minutes, secs = divmod(rest_secs, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{frames:02d}"


def _bitrate(size_bytes: Any, seconds: Any) -> Fraction:
    """平均码率（bit/s）= 字节数 × 8 / 秒数。"""
    duration = _exact_number(seconds, "seconds")
    if duration <= 0:
        raise ToolError("时长必须为正数")
    return _exact_number(size_bytes, "size_bytes") * 8 / duration


def _filesize(bitrate_bps: Any, seconds: Any) -> Fraction:
    """文件大小（字节）= 码率（bit/s）× 秒数 / 8。"""
    return _exact_number(bitrate_bps, "bitrate_bps") * _exact_number(seconds, "seconds") / 8


def _duration(size_bytes: Any, bitrate_bps: Any) -> Fraction:
    """时长（秒）= 字节数 × 8 / 码率（bit/s）。"""
    rate = _exact_number(bitrate_bps, "bitrate_bps")
    if rate <= 0:
        raise ToolError("码率必须为正数")
    return _exact_number(size_bytes, "size_bytes") * 8 / rate


FUNCTIONS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": _round,
    "min": min,
    "max": max,
    "sum": sum,
    "int": int,
    "float": float,
    "hex": hex,
    "bin": bin,
    "oct": oct,
    "divmod": divmod,
    "pow": pow,
    "sqrt": math.sqrt,
    "isqrt": math.isqrt,
    "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x),
    "exp": math.exp,
    "log": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "degrees": math.degrees,
    "radians": math.radians,
    "hypot": math.hypot,
    "floor": math.floor,
    "ceil": math.ceil,
    "trunc": math.trunc,
    "gcd": math.gcd,
    "lcm": math.lcm,
    "factorial": _factorial,
    "comb": _guard_comb(math.comb),
    "perm": _guard_comb(math.perm),
    "fraction": Fraction,
    "date": _to_date,
    "datetime": _to_datetime,
    "today": date.today,
    "now": lambda: datetime.now().replace(microsecond=0),
    "days": lambda n: timedelta(days=n),
    "hours": lambda n: timedelta(hours=n),
    "minutes": lambda n: timedelta(minutes=n),
    "seconds": lambda n: timedelta(seconds=n),
    "weeks": lambda n: timedelta(weeks=n),
    "pts_to_seconds": _pts_to_seconds,
    "seconds_to_pts": _seconds_to_pts,
    "rescale": _rescale,
    "timecode": _timecode,
    "to_timecode": _to_timecode,
    "bitrate": _bitrate,
    "filesize": _filesize,
    "duration": _duration,
}
CONSTANTS: dict[str, Any] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
    "inf": math.inf,
    "nan": math.nan,
    "True": True,
    "False": False,
}


def _pow(base: Any, exponent: Any) -> Any:
    if isinstance(base, int | Fraction) and isinstance(exponent, int):
        if abs(exponent) > MAX_POW_EXPONENT:
            raise ToolError(f"指数过大（上限 {MAX_POW_EXPONENT}）")
        size = abs(base.numerator if isinstance(base, Fraction) else base).bit_length()
        if size * abs(exponent) > MAX_POW_RESULT_BITS:
            raise ToolError("结果过大（超过 100 万位二进制），请换一种算法或用 run_command 跑脚本")
    return operator.pow(base, exponent)


def _shift(op: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    def apply(left: Any, right: Any) -> Any:
        if isinstance(right, int) and right > MAX_SHIFT:
            raise ToolError(f"移位位数过大（上限 {MAX_SHIFT}）")
        return op(left, right)

    return apply


def _true_div(exact: bool) -> Callable[[Any, Any], Any]:
    def divide(left: Any, right: Any) -> Any:
        if exact and isinstance(left, int | Fraction) and isinstance(right, int | Fraction):
            return Fraction(left) / Fraction(right)
        return operator.truediv(left, right)

    return divide


_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_UNARY: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Invert: operator.invert,
    ast.Not: operator.not_,
}


class _Evaluator:
    def __init__(self, source: str, exact: bool) -> None:
        self.source = source
        self.exact = exact
        self.binary: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
            ast.Add: operator.add,
            ast.Sub: operator.sub,
            ast.Mult: operator.mul,
            ast.Div: _true_div(exact),
            ast.FloorDiv: operator.floordiv,
            ast.Mod: operator.mod,
            ast.Pow: _pow,
            ast.LShift: _shift(operator.lshift),
            ast.RShift: _shift(operator.rshift),
            ast.BitAnd: operator.and_,
            ast.BitOr: operator.or_,
            ast.BitXor: operator.xor,
        }

    def eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return self.eval(node.body)
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool) or value is None:
                return value
            if isinstance(value, float) and self.exact:
                text = ast.get_source_segment(self.source, node) or repr(value)
                try:
                    return Fraction(text.replace("_", ""))
                except ValueError:
                    return Fraction(value)
            if isinstance(value, int | float | complex | str):
                return value
            raise ToolError(f"不支持的常量：{value!r}")
        if isinstance(node, ast.Name):
            if node.id in CONSTANTS:
                return CONSTANTS[node.id]
            raise ToolError(f"未知名字：{node.id}（可用常量：{', '.join(CONSTANTS)}）")
        if isinstance(node, ast.BinOp):
            op = self.binary.get(type(node.op))
            if op is None:
                raise ToolError(f"不支持的运算符：{type(node.op).__name__}")
            return op(self.eval(node.left), self.eval(node.right))
        if isinstance(node, ast.UnaryOp):
            return _UNARY[type(node.op)](self.eval(node.operand))
        if isinstance(node, ast.BoolOp):
            values = [self.eval(v) for v in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            return any(values)
        if isinstance(node, ast.Compare):
            left = self.eval(node.left)
            for op_node, comparator in zip(node.ops, node.comparators, strict=True):
                op = _COMPARE.get(type(op_node))
                if op is None:
                    raise ToolError(f"不支持的比较：{type(op_node).__name__}")
                right = self.eval(comparator)
                if not op(left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self.eval(node.body) if self.eval(node.test) else self.eval(node.orelse)
        if isinstance(node, ast.Tuple | ast.List):
            return [self.eval(item) for item in node.elts]
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
                name = node.func.id if isinstance(node.func, ast.Name) else "该调用"
                raise ToolError(f"不支持的函数：{name}（可用：{', '.join(FUNCTIONS)}）")
            if node.keywords:
                raise ToolError("函数不支持关键字参数")
            args = [self.eval(arg) for arg in node.args]
            return FUNCTIONS[node.func.id](*args)
        raise ToolError(f"不支持的语法：{type(node).__name__}")


def _format_timedelta(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    sign = "-" if total < 0 else ""
    total = abs(total)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    hours_total = delta.total_seconds() / 3600
    return (
        f"{sign}{days} 天 {hours} 小时 {minutes} 分 {seconds} 秒"
        f"（共 {delta.total_seconds():g} 秒，约 {hours_total:.6g} 小时）"
    )


def format_result(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        text = str(value)
        if len(text) > MAX_RESULT_CHARS:
            return f"{text[:200]}…（共 {len(text)} 位十进制数字）"
        if abs(value) < 1 << 128:
            return f"{text}  (hex {hex(value)}, bin {bin(value)})"
        return f"{text}（{len(text)} 位）"
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return format_result(value.numerator)
        return f"{value}（≈ {float(value):.17g}）"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, timedelta):
        return _format_timedelta(value)
    if isinstance(value, datetime):
        return f"{value.isoformat(sep=' ')}（星期{'一二三四五六日'[value.weekday()]}）"
    if isinstance(value, date):
        return f"{value.isoformat()}（星期{'一二三四五六日'[value.weekday()]}）"
    if isinstance(value, list):
        return "[" + ", ".join(format_result(v).split("  (hex")[0] for v in value) + "]"
    text = str(value)
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + "…"


def evaluate(expression: str, *, exact: bool = False) -> Any:
    """解析并求值；任何问题都抛 ToolError。"""
    source = expression.strip()
    if not source:
        raise ToolError("表达式不能为空")
    if len(source) > MAX_EXPRESSION_CHARS:
        raise ToolError(f"表达式过长（上限 {MAX_EXPRESSION_CHARS} 字符）")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ToolError(f"表达式语法错误：{exc.msg}") from exc
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ToolError("表达式太复杂；复杂计算请写 Python 脚本用 run_command 执行")
    try:
        return _Evaluator(source, exact).eval(tree)
    except ToolError:
        raise
    except ZeroDivisionError as exc:
        raise ToolError("除数为零") from exc
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise ToolError(f"计算失败：{exc}") from exc


async def _calculate(args: CalculateArgs, context: ToolContext) -> str:
    value = evaluate(args.expression, exact=args.exact)
    return f"{args.expression.strip()} = {format_result(value)}"


def register_calc_tool(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="calculate",
            description=(
                "确定性计算器（Python 语义，不执行任意代码）：整数任意精度、浮点、按位运算/移位"
                "（整数结果附 hex/bin）、math 函数（sqrt/log/sin/comb/gcd/factorial…）、"
                "日期时间（date/datetime/today()/now()/days()/hours()，可相减求间隔）、"
                "音视频时间戳（pts_to_seconds(pts, '1/90000') 精确秒数；seconds_to_pts(s, tb)；"
                "rescale(v, from_tb, to_tb) 等价 av_rescale_q，最近取整、半数远离零；"
                "timecode('01:02:03:04', 25) → 秒，'HH:MM:SS;FF' 为丢帧，29.97/59.94 按 "
                "N*1000/1001；to_timecode(s, fps, drop)；bitrate(字节, 秒) → bit/s、"
                "filesize(bit/s, 秒) → 字节、duration(字节, bit/s) → 秒）。"
                "exact=true 时小数按分数精确计算。凡是需要准确数值的算术、换算、日期间隔都用它，"
                "不要心算。只读，不需要审批。"
            ),
            args_model=CalculateArgs,
            handler=_calculate,
            read_only=True,
        )
    )
