"""成本分期尺（2026-11-21 AW 轮，CONTEXT.md「成本分期尺」）。

一笔间接成本录总额 + 期数，从录入当月起向后摊 N 个月。前 N−1 期＝总额÷期数 **ROUND_DOWN（截断）到分**，
末期＝总额−Σ前面各期。选截断而不是四舍五入，是因为极小金额分多期（如 0.06÷10）四舍五入会把末期算成负数；
截断保证末期≥各期、永不出负数或零尾期，且 Σ各期＝总额。这是独立第三把尺，与 round_cent（源值四舍五入）、
_ceil_cent（见位进分）、分摊尺（余数归收入最大店）都不同。
"""

from decimal import ROUND_DOWN, Decimal

from app.core.exceptions import CustomException

from ..common.numbers import MONEY_QUANT


def split_installments(total: Decimal, periods: int) -> list[Decimal]:
    """把总额切成 periods 期：前 N−1 期截断到分，末期补余数。Σ各期 == total。"""
    if periods < 1:
        raise CustomException(msg="期数至少为 1")
    if periods == 1:
        return [total]
    base = (total / periods).quantize(MONEY_QUANT, rounding=ROUND_DOWN)
    last = total - base * (periods - 1)
    return [base] * (periods - 1) + [last]


def add_months(month: str, n: int) -> str:
    """YYYY-MM 往后推 n 个月（跨年正确）。"""
    year, mon = (int(x) for x in month.split("-"))
    total = year * 12 + (mon - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"