from __future__ import annotations

from datetime import datetime, timedelta
from fractions import Fraction

import pytest

from xsgent.agent.calc_tool import (
    MAX_ITEMS,
    MAX_RESULT_CHARS,
    evaluate,
    format_result,
    percentile,
    stats,
)
from xsgent.agent.tools import ToolError


def test_sequence_operations() -> None:
    assert evaluate("sorted([3,1,2])[-1]") == 3
    assert evaluate("range(9,0,-2)[1:20:2]") == [7, 3]
    assert evaluate("unique([2,1,2,3])[::-1]") == [3, 1, 2]
    assert evaluate("count([2,1,2],2)") == 2
    assert evaluate("len(zip(range(5),[1,2]))") == 2
    assert evaluate("zip(range(5),[1,2])[1][0]") == 1
    assert evaluate(f"len(range({MAX_ITEMS}))") == MAX_ITEMS
    assert len(format_result(evaluate(f"range({MAX_ITEMS})"))) <= MAX_RESULT_CHARS


def test_statistics() -> None:
    assert evaluate("mean([1,2,6])") == 3
    assert evaluate("median([3,1,4,2])") == 2.5
    assert evaluate("stdev([1,2,3])") == 1
    assert evaluate("pstdev([1,3])") == 1
    assert evaluate("variance([1,3])") == 2
    assert evaluate("quantiles([4,1,3,2])") == [1.75, 2.5, 3.25]
    assert evaluate("quantiles(range(5),2)") == [2]
    assert evaluate("stats([1,2,3])") == stats(iter([1, 2, 3]))
    assert stats([1])["stdev"] is None
    assert "mean: 2" in format_result(stats([1, 2, 3]))


def test_percentile_and_exact_statistics() -> None:
    values = [30, 0, 10, 20]
    assert [percentile(values, p) for p in (0, 25, 100)] == [0, 7.5, 30]
    assert values == [30, 0, 10, 20]
    assert evaluate("mean([1,1,2])", exact=True) == Fraction(4, 3)
    assert evaluate("percentile([0.1,0.2],30)", exact=True) == Fraction(13, 100)
    assert evaluate("stats([0.1,0.2])", exact=True)["p90"] == Fraction(19, 100)
    assert evaluate("quantiles([0.1,0.2])", exact=True)[0] == Fraction(1, 8)


def test_dates_and_intervals() -> None:
    assert evaluate("date(2024,2,29) + weeks(1)") == evaluate('date("2024-03-07")')
    assert evaluate("datetime(2024,1,1,1,2,3) + minutes(2) + seconds(1)") == datetime(
        2024, 1, 1, 1, 4, 4
    )
    assert evaluate('datetime("2024-01-01")') == evaluate("datetime(2024,1,1)")
    assert evaluate("seconds(0.125)", exact=True) == timedelta(milliseconds=125)


@pytest.mark.parametrize(
    "expression",
    [
        "range(10001)",
        "[range(100)] * 1000",
        "sum([range(6000),range(6000)], [])",
        "pow(2,100001)",
        "2 ** fraction(100001)",
        "range(0,10,0)",
        "zip(range(6000),range(6000))",
        "quantiles([1],10001)",
        "[1]*10001",
        "[1][3]",
        "[1][::0]",
        "mean([])",
        "median([nan])",
        "variance([1])",
        "percentile([1],101)",
        "percentile([1],-1)",
        "stats([])",
        "date(2023,2,29)",
        "sorted([1],reverse=True)",
        "[x for x in range(3)]",
        "[1][0].__class__",
        'open("x")[0]',
    ],
)
def test_rejection_includes_examples(expression: str) -> None:
    with pytest.raises(ToolError, match="示例") as error:
        evaluate(expression)
    assert "run_command" not in str(error.value)
