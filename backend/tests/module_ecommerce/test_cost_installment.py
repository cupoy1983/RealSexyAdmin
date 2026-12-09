"""成本分期尺（独立第三把尺）：前 N−1 期截断到分、末期补余数，Σ各期=总额、永不出负/零尾期。"""

from decimal import Decimal

import pytest

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.cost.installment import add_months, split_installments


def test_100_over_3_remainder_to_last() -> None:
    assert split_installments(Decimal("100"), 3) == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]


def test_default_single_period() -> None:
    assert split_installments(Decimal("12000.00"), 1) == [Decimal("12000.00")]


def test_tiny_amount_many_periods_no_negative_no_zero_tail() -> None:
    """0.06÷10：四舍五入会把末期算成负数；截断保证末期≥各期、Σ=总额。"""
    parts = split_installments(Decimal("0.06"), 10)
    assert len(parts) == 10
    assert sum(parts) == Decimal("0.06")
    assert all(p >= 0 for p in parts)
    assert parts[-1] >= max(parts[:-1])
    assert parts[-1] == Decimal("0.06")


def test_sum_equals_total_across_cases() -> None:
    for total, periods in [
        (Decimal("0.01"), 3), (Decimal("1.00"), 7), (Decimal("99999.99"), 12),
        (Decimal("0.07"), 4), (Decimal("123.45"), 6),
    ]:
        parts = split_installments(total, periods)
        assert len(parts) == periods
        assert sum(parts) == total
        assert parts[-1] >= max(parts[:-1])


def test_periods_below_one_rejected() -> None:
    with pytest.raises(CustomException):
        split_installments(Decimal("100"), 0)


def test_add_months_cross_year() -> None:
    assert add_months("2026-11", 2) == "2027-01"
    assert add_months("2026-12", 1) == "2027-01"
    assert add_months("2026-01", 0) == "2026-01"
    assert add_months("2026-09", 11) == "2027-08"