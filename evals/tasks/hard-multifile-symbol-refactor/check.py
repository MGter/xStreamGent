"""隐藏检查：验证跨 4 模块重命名彻底、签名 keyword-only、CLI 与向后兼容均正确。"""

import inspect
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, no_match, passed, python, same_as_original

same_as_original("tests/test_smoke.py")
no_match(r"\bcompute_balance\b", "ledger/*.py")

sys.path.insert(0, str(WORKSPACE))
import ledger  # noqa: E402
from ledger.calculator import calculate_net_balance  # noqa: E402
from ledger.models import Entry  # noqa: E402
from ledger.reporting import format_summary  # noqa: E402

if hasattr(ledger, "compute_balance"):
    fail("ledger 不应再导出 compute_balance")
if "calculate_net_balance" not in getattr(ledger, "__all__", []):
    fail("ledger.__all__ 必须包含 calculate_net_balance")

sig = inspect.signature(calculate_net_balance)
param = sig.parameters.get("include_pending")
if param is None or param.kind != inspect.Parameter.KEYWORD_ONLY or param.default is not False:
    fail(f"calculate_net_balance 签名错误：{sig}")

entries = [
    Entry("a", Decimal("50.25"), "settled"),
    Entry("a", Decimal("12.75"), "pending"),
    Entry("a", Decimal("-100.00"), "cancelled"),
    Entry("b", Decimal("-2.00"), "settled"),
]
if calculate_net_balance(entries) != Decimal("48.25"):
    fail("默认 include_pending=False 结果错误")
if calculate_net_balance(entries, include_pending=True) != Decimal("61.00"):
    fail("include_pending=True 结果错误")
if format_summary(entries) != "balance=48.25":
    fail("format_summary 默认输出错误")
if format_summary(entries, include_pending=True) != "balance=61.00":
    fail("format_summary include_pending=True 输出错误")

code1, out1 = python("-m", "ledger.cli")
code2, out2 = python("-m", "ledger.cli", "--include-pending")
if code1 != 0 or out1.strip() != "balance=100.00":
    fail(f"CLI 默认输出错误：code={code1} out={out1!r}")
if code2 != 0 or out2.strip() != "balance=125.50":
    fail(f"CLI --include-pending 输出错误：code={code2} out={out2!r}")

passed("跨 4 模块重构及全部契约检查通过")
