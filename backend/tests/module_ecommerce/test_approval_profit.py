import json
from decimal import Decimal

from app.plugin.module_ecommerce.profit.service import APPLICATION, RECEIPT, WAREHOUSE, approval_amounts


def detail(**cells):
    return json.dumps([{"rowValue": [{"label": key, "value": value} for key, value in cells.items()]}])


def test_approval_profit_accounts_use_their_own_detail_fields():
    assert approval_amounts(RECEIPT, {"表格": detail(**{"收款金额（元）": "12.34"})}) == [
        ("dingtalk_revenue", Decimal("12.34")),
    ]
    assert approval_amounts(WAREHOUSE, {"清单": detail(合计="31.00")}) == [
        ("warehouse_fee", Decimal("31.00")),
    ]
    assert approval_amounts(APPLICATION, {
        "支出费用类型": "推广费用（销量权重）",
        "详单": detail(**{"选择本/佣": "本金", "合计": "45.00"}),
    }) == [("principal_pending_reconciliation", Decimal("45.00"))]


def test_profit_endpoint_returns_monthly_approval_report(test_client, auth_headers):
    response = test_client.get("/ecommerce/profit/approval-month", params={"month": "2026-11"}, headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["approval_count"] == 0
