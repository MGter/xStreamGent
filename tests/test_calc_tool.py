"""calculate 工具：确定性计算，拒绝任意代码。"""

from __future__ import annotations

import json
from datetime import date
from fractions import Fraction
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
        ("import statistics; mean([1,2])", "仅支持单个表达式"),
        ("d=[1,2,3]; sum(d)", "仅支持单个表达式"),
        ("gaps=[1,2]; print(gaps)", "仅支持单个表达式"),
    ],
)
def test_rejects_unsafe_or_invalid(expression: str, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        evaluate(expression)


async def test_calculate_tool_registered(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    result = await registry.execute("calculate", json.dumps({"expression": "6 * 7"}))
    assert result == "6 * 7 = 42  (hex 0x2a, bin 0b101010)"


# ---- 音视频时间戳 ----------------------------------------------------------


def test_pts_to_seconds_is_exact() -> None:
    assert evaluate('pts_to_seconds(183003, "1/90000")') == Fraction(183003, 90000)
    assert evaluate("pts_to_seconds(183003, fraction(1, 90000))") == Fraction(183003, 90000)
    assert evaluate("pts_to_seconds(1001, [1, 30000])") == Fraction(1001, 30000)
    assert evaluate('pts_to_seconds(-2048, "1/10240")') == Fraction(-2048, 10240)


def _av_rescale_q(value: int, src: Fraction, dst: Fraction) -> int:
    """参照实现：a*bq/cq 按最近取整、半数远离零（AV_ROUND_NEAR_INF）。"""
    num = value * src.numerator * dst.denominator
    den = src.denominator * dst.numerator
    q, r = divmod(abs(num), den)
    if 2 * r >= den:
        q += 1
    return q if num >= 0 else -q


@pytest.mark.parametrize(
    ("value", "src", "dst"),
    [
        (183003, "1/90000", "1/1000"),
        (1, "1/3", "1/2"),  # 2/3 → 1
        (-1, "1/3", "1/2"),
        (1, "1/4", "1/2"),  # 恰好 1/2 → 远离零取 1
        (-1, "1/4", "1/2"),  # -1/2 → -1
        (3, "1/4", "1/2"),  # 3/2 → 2
        (2**62, "1/90000", "1/48000"),
        (1001, "1/30000", "1/90000"),
    ],
)
def test_rescale_matches_av_rescale_q(value: int, src: str, dst: str) -> None:
    expected = _av_rescale_q(value, Fraction(src), Fraction(dst))
    assert evaluate(f'rescale({value}, "{src}", "{dst}")') == expected


def test_seconds_to_pts_rounding() -> None:
    assert evaluate('seconds_to_pts(1.5, "1/90000")') == 135000
    assert evaluate('seconds_to_pts(0.1, "1/90000")') == 9000  # 0.1 按十进制精确，不受浮点误差
    # 1/3 秒 × 90000 = 30000 正好整数；1/7 秒按最近取整
    assert evaluate('seconds_to_pts(1/7, "1/90000")', exact=True) == round(Fraction(90000, 7))
    assert evaluate('seconds_to_pts(0.5, "1")') == 1  # 半数远离零
    assert evaluate('seconds_to_pts(-0.5, "1")') == -1


def test_timecode_non_drop() -> None:
    expected = Fraction((1 * 3600 + 2 * 60 + 3) * 25 + 4, 25)
    assert evaluate('timecode("01:02:03:04", 25)') == expected
    assert evaluate("to_timecode(3723.16, 25)") == "01:02:03:04"
    # 29.97 非丢帧：帧号按 30 计，时间按 30000/1001
    frames = (10 * 60) * 30
    assert evaluate('timecode("00:10:00:00", 29.97)') == frames * Fraction(1001, 30000)


def test_timecode_drop_frame() -> None:
    rate = Fraction(30000, 1001)
    # 丢帧：每分钟跳过 ;00 ;01，第 10 分钟不跳 → 00:01:00;02 是第 1800 帧，00:10:00;00 是 17982 帧
    assert evaluate('timecode("00:01:00;02", 29.97)') == 1800 / rate
    assert evaluate('timecode("00:10:00;00", "30000/1001")') == (10 * 60 * 30 - 9 * 2) / rate
    assert evaluate("to_timecode(1800 * 1001 / 30000, 29.97, True)", exact=True) == "00:01:00;02"
    # 59.94 每分钟丢 4 个帧号
    assert evaluate('timecode("00:01:00;04", 59.94)') == 3600 / Fraction(60000, 1001)
    with pytest.raises(ToolError, match="不存在"):
        evaluate('timecode("00:01:00;01", 29.97)')
    with pytest.raises(ToolError, match="NTSC"):
        evaluate('timecode("00:01:00;01", 25)')


def test_timecode_drop_frame_round_trip() -> None:
    from xsgent.agent.calc_tool import FUNCTIONS

    to_tc, from_tc = FUNCTIONS["to_timecode"], FUNCTIONS["timecode"]
    for fps, period in ((29.97, Fraction(1001, 30000)), (59.94, Fraction(1001, 60000))):
        for frame in range(0, 60 * 60 * 61, 97):  # 覆盖一个多小时、跨越 10 分钟边界
            text = to_tc(frame * period, fps, True)
            assert from_tc(text, fps) == frame * period, text


def test_bitrate_filesize_duration() -> None:
    assert evaluate("bitrate(1_000_000, 8)") == 1_000_000
    assert evaluate("bitrate(1000, 3)") == Fraction(8000, 3)
    assert evaluate("filesize(5_000_000, 60)") == 5_000_000 * 60 // 8
    assert evaluate("duration(1000, 8000)") == 1
    assert evaluate("duration(1234567, 2_500_000)") == Fraction(1234567 * 8, 2_500_000)
    with pytest.raises(ToolError, match="正数"):
        evaluate("duration(1, 0)")
    with pytest.raises(ToolError, match="time_base"):
        evaluate('pts_to_seconds(1, "abc")')
