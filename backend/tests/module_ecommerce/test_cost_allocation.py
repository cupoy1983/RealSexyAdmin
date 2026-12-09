"""成本分摊尺（纯函数）：精确到分、余数归收入最大店（并列取小 id）、Σ份额=总额；分母 0 均分。

刻意构造「余数去向」与「四舍五入后份额最大店」不一致的用例，锁死这把尺不同于见位进分/均分。
"""

from decimal import Decimal

import pytest

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.cost.allocation import apportion_by_revenue


def test_remainder_to_max_revenue_store() -> None:
    """0.11 按 1:2:3 摊 →  rounded 0.02/0.04/0.06 合 0.12，余 −0.01 归收入最大店 3。"""
    shares = apportion_by_revenue(Decimal("0.11"), {1: Decimal(1), 2: Decimal(2), 3: Decimal(3)})
    assert shares == {1: Decimal("0.02"), 2: Decimal("0.04"), 3: Decimal("0.05")}
    assert sum(shares.values()) == Decimal("0.11")


def test_tie_revenue_takes_smallest_id() -> None:
    """收入并列时余数归 store_id 最小者。"""
    shares = apportion_by_revenue(Decimal("1.00"), {1: Decimal(1), 2: Decimal(1), 3: Decimal(1)})
    assert shares == {1: Decimal("0.34"), 2: Decimal("0.33"), 3: Decimal("0.33")}
    assert sum(shares.values()) == Decimal("1.00")


def test_zero_denominator_even_split_remainder_to_min_id() -> None:
    shares = apportion_by_revenue(Decimal("0.10"), {1: Decimal(0), 2: Decimal(0), 3: Decimal(0)})
    assert shares == {1: Decimal("0.04"), 2: Decimal("0.03"), 3: Decimal("0.03")}
    assert sum(shares.values()) == Decimal("0.10")


def test_individual_zero_store_gets_zero() -> None:
    shares = apportion_by_revenue(Decimal("100"), {1: Decimal(0), 2: Decimal(100)})
    assert shares == {1: Decimal("0.00"), 2: Decimal("100.00")}


def test_empty_group_raises() -> None:
    with pytest.raises(CustomException):
        apportion_by_revenue(Decimal("100"), {})


def test_sum_always_equals_total() -> None:
    for total, rev in [
        (Decimal("0.01"), {1: Decimal(1), 2: Decimal(2)}),
        (Decimal("99999.99"), {1: Decimal(3), 2: Decimal(7), 3: Decimal(11)}),
        (Decimal("0.07"), {1: Decimal(0), 2: Decimal(0)}),
        (Decimal("123.45"), {5: Decimal(1), 9: Decimal(1)}),
    ]:
        shares = apportion_by_revenue(total, rev)
        assert sum(shares.values()) == total
        assert set(shares) == set(rev)