import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_order import notification
from app.plugin.module_order.model import OrderActionModel, PurchaseAttemptModel
from app.plugin.module_order.reconciliation import OrderReconciliation, compare_detail, pending_intents
from tests.module_order.test_procurement_validation import seed

ADDRESS = {"fullName": "FIXTURE", "mobile": "FIXTURE", "provinceText": "FIXTURE", "cityText": "FIXTURE", "areaText": "FIXTURE", "address": "FIXTURE"}
GROUPS = {("990001", "SPEC-A"): Decimal(2)}


def detail():
    return {
        "success": "true",
        "result": {
            "baseInfo": {"idOfStr": "990099", "buyerLoginId": "FIXTURE", "sellerOrder": False, "status": "waitbuyerpay", "createTime": ("20261202" "000000000+0000")},
            "nativeLogistics": {"contactPerson": "FIXTURE", "mobile": "FIXTURE", "province": "FIXTURE", "city": "FIXTURE", "area": "FIXTURE", "address": "FIXTURE"},
            "productItems": [{"productID": "990001", "specId": "SPEC-A", "quantity": 2, "refund": 0, "quantityFactor": 1}],
        },
    }


@pytest.mark.parametrize("case", ["buyer", "id", "closed", "time", "address", "phone", "spec", "quantity", "refund", "factor", "missing"])
def test_reconciliation_rejects_any_difference(case):
    response = detail()
    base, logistics, product = response["result"]["baseInfo"], response["result"]["nativeLogistics"], response["result"]["productItems"][0]
    if case == "buyer":
        base["sellerOrder"] = True
    if case == "id":
        base["idOfStr"] = "990098"
    if case == "closed":
        base["status"] = "cancel"
    if case == "time":
        base["createTime"] = ("20250101" "000000000+0000")
    if case == "address":
        logistics["address"] = "DIFFERENT"
    if case == "phone":
        logistics["mobile"] = "***"
    if case == "spec":
        product["specId"] = "SPEC-B"
    if case == "quantity":
        product["quantity"] = 1
    if case == "refund":
        product["refund"] = 1
    if case == "factor":
        product["quantityFactor"] = 2
    if case == "missing":
        response["result"].pop("productItems")
    assert compare_detail(response, "990099", ADDRESS, GROUPS, datetime(2026, 12, 1), datetime(2026, 12, 8))


@pytest.mark.parametrize("case", ["missing", "ambiguous", "wrong_quantity", "confirmed", "km_timeout", "km_conflict"])
def test_recover_existing_system_intent_uses_exact_read_and_never_releases_slot(test_client, case):
    now = datetime(2026, 12, 8)

    async def run():
        async with async_db_session() as db:
            row = await seed(db)
            row.state = "reconciling"
            attempt = PurchaseAttemptModel(
                id="RECOVERY-FIXTURE", sid=row.sid, active_sid=row.sid, out_order_id=row.sid,
                method="system", state="intent", created_at=now - timedelta(hours=1), updated_at=now - timedelta(hours=1),
                snapshot={"address": row.address, "validation": {"lines": [
                    {"offer_id": "990001", "spec_id": "SPEC-A", "quantity": "2"},
                ]}},
            )
            db.add(attempt)
            await db.flush()
            sid = row.sid
            raw = {"sid": sid, "sysStatus": row.source_status, "payTime": 1796083200000,
                   "orders": deepcopy(row.lines), **row.source_flags, **row.address}
            response = detail()
            response["result"]["baseInfo"]["outOrderId"] = sid
            response["result"]["nativeLogistics"]["mobile"] = row.address["receiverPhone"]
            if case == "wrong_quantity":
                response["result"]["productItems"][0]["quantity"] = 3
            lookup = AsyncMock(return_value=None if case == "missing" else "990099")
            if case == "ambiguous":
                lookup.side_effect = CustomException(msg="同号有多个交易")
            source = AsyncMock(return_value=raw)
            if case == "km_timeout":
                source.side_effect = TimeoutError()
            if case == "km_conflict":
                attempt.snapshot = {**attempt.snapshot, "km_purchase_code": "EXPECTED"}
                raw["orders"][0]["caigouCode"] = "OTHER"
            with (
                patch("app.plugin.module_order.reconciliation.utcnow", return_value=now),
                patch("app.plugin.module_order.reconciliation.kuaimai_orders.detail", source),
                patch("app.plugin.module_order.reconciliation.check_existing_purchase", AsyncMock(return_value=None)) as km,
                patch("app.plugin.module_order.reconciliation.ali1688_orders.detail", AsyncMock(return_value=response)) as reader,
                patch("app.plugin.module_order.reconciliation.ali1688_orders.order_by_external_id", lookup),
            ):
                assert await pending_intents(db, now) == [sid]
                await OrderReconciliation(db).recover_intent(sid)
                lookup.assert_awaited_once_with(datetime(2026, 12, 1), now, sid)
                assert source.await_count >= 1
                assert km.await_count == int(case == "km_conflict")
                assert reader.await_count == (0 if case in {"missing", "ambiguous", "km_timeout", "km_conflict"} else 1)
                await db.refresh(row)
                await db.refresh(attempt)
                assert row.state == ("purchased" if case == "confirmed" else "paused")
                if case != "confirmed":
                    assert "禁止重复下单" in row.reason and row.notification is None
                if case == "missing":
                    sender = AsyncMock()
                    with (
                        patch.object(notification, "notice_settings", return_value=notification.NoticeSettings(ORDER_DINGTALK_NOTIFY_ENABLED=True)),
                        patch.object(notification, "route", return_value=notification.Route("fixture-group", "fixture-system", 30)),
                        patch.object(notification, "send_group", sender),
                    ):
                        assert await notification.notify_one(db, None, sid) == "sent"
                        assert await notification.notify_one(db, None, sid) == "skipped"
                    sender.assert_awaited_once()
                    assert "请人工在快麦和 1688 核对，禁止重复下单" in sender.await_args.args[1]
                assert attempt.platform_order_id == ("990099" if case == "confirmed" else None)
                assert attempt.active_sid == sid and attempt.updated_at == now
                assert await pending_intents(db, now) == []
                assert await db.scalar(select(func.count()).select_from(OrderActionModel)) == 0
            await db.rollback()

    asyncio.run(run())


def test_manual_purchase_routes_are_removed(test_client):
    assert test_client.post("/order/purchase-number/FIXTURE", json={"order_id": "990099"}).status_code == 404
    assert test_client.post("/order/match/FIXTURE").status_code == 404
