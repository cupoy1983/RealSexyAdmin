"""金额闸：正数、最多 2 位小数（第 3 位非零拒收带原值）、尾零放行、不设上限。"""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.cost.schema import CostDetailCreateSchema
from app.plugin.module_ecommerce.cost.service import CostDetailService


def _svc(ec_auth) -> CostDetailService:
    return CostDetailService(ec_auth, None)  # _validate_amount 不碰 db


def test_negative_and_zero_rejected(ec_auth) -> None:
    for bad in (Decimal("-1"), Decimal("0"), Decimal("-0.01")):
        with pytest.raises(CustomException):
            _svc(ec_auth)._validate_amount(bad)


def test_third_decimal_rejected_with_original_value(ec_auth) -> None:
    with pytest.raises(CustomException) as ei:
        _svc(ec_auth)._validate_amount(Decimal("3.001"))
    assert "3.001" in str(ei.value.msg)


def test_trailing_zero_allowed(ec_auth) -> None:
    _svc(ec_auth)._validate_amount(Decimal("3.110"))  # 与 3.11 同数，放行
    _svc(ec_auth)._validate_amount(Decimal("3.11"))


def test_no_upper_limit(ec_auth) -> None:
    _svc(ec_auth)._validate_amount(Decimal("99999999.99"))


def test_schema_rejects_non_positive_at_boundary() -> None:
    for bad in ("0", "-5"):
        with pytest.raises(ValidationError):
            CostDetailCreateSchema(amount=Decimal(bad), cost_month="2026-09", cost_type="warehouse_rent")