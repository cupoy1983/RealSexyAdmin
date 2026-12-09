"""成本月份：复用 validate_month（格式 + 拒未来月），不套「往前三个月」窗口；并坐实 cost 路由已注册。"""

from fastapi.testclient import TestClient

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.common.import_batch.service import validate_month

import pytest


def test_bad_format_rejected() -> None:
    for bad in ("2026-9", "2026-13", "202609", "abc", ""):
        with pytest.raises(CustomException):
            validate_month(bad, field_name="成本月份")


def test_future_month_rejected() -> None:
    with pytest.raises(CustomException):
        validate_month("2999-01", field_name="成本月份")


def test_no_three_month_window() -> None:
    """很久以前的月份照样放行——成本月份不套导入那套「往前三个月」窗口。"""
    assert validate_month("2000-01", field_name="成本月份") == "2000-01"


def test_cost_routes_registered(test_client: TestClient, auth_headers) -> None:
    """走真实 create_app 路径确认 /ecommerce/cost 已挂（裸解释器 _build 计数是假象）。"""
    for method, path in (
        ("GET", "/ecommerce/cost/list"),
        ("GET", "/ecommerce/cost/allocation/list"),
        ("POST", "/ecommerce/cost/allocate/2026-09"),
    ):
        resp = test_client.request(method, path, headers=auth_headers)
        assert resp.status_code != 404, f"{method} {path} 返回 404，cost 路由未注册"