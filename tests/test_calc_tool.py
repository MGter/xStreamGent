"""calculate 工具：确定性计算，拒绝任意代码。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from xsgent.agent.calc_tool import evaluate, format_result
from xsgent.agent.tools import ToolError, build_default_registry


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("2**64 - 1", "18446744073709551615  (hex 0xffffffffffffffff, bin 0b" + "1" * 64 + ")"),
        ("(0x1F << 4) | 3", "499  (hex 0x1f3, bin 0b111110011)"),
        ("7 // 2, 7 % 2, -7 // 2", "[3, 1, -4]"),
        ("comb(52, 5)", f"2598960  (hex {hex(2598960)}, bin {bin(2598960)})"),
        ("0.1 + 0.2", "0.30000000000000004"),
        ("1 < 2 < 3 and not False", "True"),
    ],
)
def test_evaluate_and_format(expression: str, expected: str) -> None:
    assert format_result(evaluate(expression)) == expected


def test_exact_mode_uses_fractions() -> None:
    assert format_result(evaluate("0.1 + 0.2", exact=True)) == "3/10（≈ 0.29999999999999999）"
    assert format_result(evaluate("1/3 + 1/6", exact=True)) == "1/2（≈ 0.5）"
    assert format_result(evaluate("0.5 * 4", exact=True)).startswith("2  (hex 0x2")


def test_dates_and_intervals() -> None:
    assert format_result(evaluate('date("2026-12-31") - date("2026-01-01")')).startswith(
        "364 天 0 小时 0 分 0 秒"
    )
    assert format_result(evaluate('date("2026-12-21") + days(10)')) == "2026-12-31（星期四）"
    assert format_result(evaluate('datetime("2026-12-21 08:00") + hours(36)')) == (
        "2026-12-22 20:00:00（星期二）"
    )
    assert evaluate("today()") == date.today()


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("__import__('os').system('id')", "不支持的函数"),
        ("(1).__class__", "不支持的语法"),
        ("open('x')", "不支持的函数"),
        ("x + 1", "未知名字"),
        ("lambda: 1", "不支持的语法"),
        ("1 / 0", "除数为零"),
        ("10 ** 10 ** 10", "指数过大"),
        ("1 << 10**9", "移位位数过大"),
        ("factorial(10**6)", "参数过大"),
        ("sqrt(-1)", "计算失败"),
        ("1 +", "语法错误"),
        ('date("21/12/2026")', "日期格式不对"),
    ],
)
def test_rejects_unsafe_or_invalid(expression: str, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        evaluate(expression)


async def test_calculate_tool_registered(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    result = await registry.execute("calculate", json.dumps({"expression": "6 * 7"}))
    assert result == "6 * 7 = 42  (hex 0x2a, bin 0b101010)"
