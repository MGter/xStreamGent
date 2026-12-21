"""calculate 工具：确定性计算，不让模型“心算”。

用 Python ``ast`` 解析表达式，只允许白名单里的节点、函数和常量，不执行任意代码、
不访问属性、不导入模块。支持：

- 整数（任意精度）、浮点、按位运算与移位；整数结果附带十六进制/二进制；
- ``exact=True``：小数字面量按 ``Fraction`` 精确计算（0.1 + 0.2 == 3/10），除法得到分数；
- ``math`` 里的常用函数与常量；
- 日期时间：``date("2026-12-21")``、``datetime("2026-12-21 08:00")``、``today()``、``now()``、
  ``days(n)`` / ``hours(n)`` / ``minutes(n)`` / ``seconds(n)``，可以相减得到间隔、加减间隔。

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
            "'comb(52, 5)'、'date(\"2026-12-31\") - today()'、'now() + hours(36)'"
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
                "日期时间（date/datetime/today()/now()/days()/hours()，可相减求间隔）。"
                "exact=true 时小数按分数精确计算。凡是需要准确数值的算术、换算、日期间隔都用它，"
                "不要心算。只读，不需要审批。"
            ),
            args_model=CalculateArgs,
            handler=_calculate,
            read_only=True,
        )
    )
