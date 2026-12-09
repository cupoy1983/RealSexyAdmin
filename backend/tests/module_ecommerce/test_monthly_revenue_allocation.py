from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.plugin.module_ecommerce.cost.model import NATURE_APPORTION
from app.plugin.module_ecommerce.profit import revenue


@pytest.mark.asyncio
async def test_confirmed_revenue_allocates_warehouse_and_owner_costs(monkeypatch):
    db = AsyncMock()
    membership = Mock()
    membership.all.return_value = [(1, "店铺甲", 7), (2, "店铺乙", 7)]
    orders = Mock()
    orders.all.return_value = [(1, Decimal("40")), (2, Decimal("30"))]
    db.execute.side_effect = [membership, orders]
    db.scalar.side_effect = [SimpleNamespace(status="confirmed", batch_no="order-test"), None]
    costs = Mock()
    costs.all.return_value = [
        SimpleNamespace(nature=NATURE_APPORTION, tag_id=7, cost_type="warehouse_rent", amount=Decimal("25.00")),
    ]
    db.scalars.return_value = costs
    monkeypatch.setattr(revenue, "approval_profit_month", AsyncMock(return_value={
        "stores": [{"store_id": 1, "amounts": {"dingtalk_revenue": "30.00"}}],
        "pending_count": {}, "malformed_approval_count": 0,
        "totals": {"warehouse_fee": "10.01"},
    }))
    report = await revenue.monthly_allocation(db, "2026-11", confirmed=True)
    assert [Decimal(row["actual_revenue"]) for row in report["stores"]] == [Decimal("70"), Decimal("30")]
    assert [row["warehouse_share"] for row in report["stores"]] == ["7.01", "3.00"]
    assert [row["cost_share"] for row in report["stores"]] == ["17.50", "7.50"]
    assert [row["fee_shares"]["warehouse_rent"] for row in report["stores"]] == ["17.50", "7.50"]
