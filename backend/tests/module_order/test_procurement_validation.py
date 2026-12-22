import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.database import async_db_session
from app.plugin.module_order.model import SourceOrderModel
from app.plugin.module_order.schema import ConfigUpdateSchema
from app.plugin.module_order.service import OrderService
from app.plugin.module_order.purchase_checks import quote_sale
from app.plugin.module_order.validation import check_mapping
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SkuDeliveryModel
from app.plugin.module_product.capture.pool_model import CapturedProduct
from app.plugin.module_product.mapping.model import MirrorModel, MirrorStateModel
from app.plugin.module_product.mapping.procurement import ProcurementCatalog
from app.plugin.module_product.mapping.schema import LocalProcurementSchema


async def seed(db, local=False):
    await OrderService(db).save_config(ConfigUpdateSchema(auto_purchase_enabled=False, payment_start="2026-01-01T00:00:00+08:00"))
    if local:
        db.add(CapturedProduct(id=880003, source_id="990001", source_url="https://detail.1688.com/offer/990001.html", title="验证夹具", category_code="FIXTURE", sequence=1, code="collect-FIXTURE-0001",
            snapshot={"currency": "CNY", "sku": {"variants": [{"sku_code": "collect-FIXTURE-0001-01", "source_sku_id": "880004", "spec_id": "SPEC-A", "price": "10", "delivery_mode": "dropship",
                "procurement": {"target_key": "pool:880003:collect-FIXTURE-0001-01", "offer_id": "990001", "spec_id": "SPEC-A"}}]}}))
        identity = {"outerId": "collect-FIXTURE-0001-01"}
    else:
        item = ItemModel(sys_item_id=880001, outer_id="PROC-FIXTURE", title="验证夹具")
        db.add(item)
        await db.flush()
        db.add(ItemSkuModel(item_id=item.id, sys_sku_id=880002, sku_outer_id="PROC-FIXTURE-01", properties_name="默认", purchase_price=Decimal("10")))
        db.add(SkuDeliveryModel(sku_key="km:880001:880002", sku_outer_id="PROC-FIXTURE-01", delivery_mode="dropship", updated_by=1))
        # 商品同步测试可能已创建这条单例，在本测试事务内覆盖并随事务回滚。
        await db.merge(MirrorStateModel(id=1, last_success_at=datetime(2026, 12, 7), row_count=1, last_error=""))
        db.add(MirrorModel(id="PROC-MAPPING", product_id="990001", sys_item_id="880001", payload={"id": "PROC-MAPPING", "productId": "990001", "specId": "SPEC-A", "skuId": "880004", "sysItemId": "880001", "sysSkuId": "880002", "skuOuterId": "PROC-FIXTURE-01", "mappingMultiple": 1}))
        identity = {"itemSysId": 880001, "skuSysId": 880002, "sysOuterId": "PROC-FIXTURE-01"}
    row = SourceOrderModel(sid="PROC-FIXTURE-ORDER", shop_id="FIXTURE-SHOP", paid_at=datetime(2026, 12, 1), source_status="WAIT_AUDIT", state="pending", reason="待校验",
        source_flags={"isCancel": 0, "isRefund": 0, "unifiedStatus": "WAIT_SEND_GOODS"},
        address={"receiverName": "FIXTURE", "receiverPhone": "fixture-phone", "receiverState": "FIXTURE", "receiverCity": "FIXTURE", "receiverDistrict": "FIXTURE", "receiverAddress": "FIXTURE"},
        lines=[{**identity, "id": "LINE-FIXTURE", "num": 2, "refundStatus": "NO_REFUND", "sysStatus": "WAIT_AUDIT"}], synced_at=datetime(2026, 12, 7))
    db.add(row)
    await db.flush()
    return row


async def check_purchase(db, row):
    raw = {
        **row.source_flags, **row.address, "sid": row.sid, "tid": "FIXTURE-TID",
        "payTime": int(row.paid_at.replace(tzinfo=UTC).timestamp() * 1000),
        "sysStatus": row.source_status, "orders": row.lines,
    }
    return await quote_sale(db, raw, SimpleNamespace(), datetime(2026, 12, 7))


@pytest.mark.parametrize("local", [False, True])
def test_masked_order_no_preview_for_both_catalogs(test_client, local):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db, local)
                row.address = {**row.address, "receiverName": "***", "receiverPhone": "1****", "receiverAddress": "***"}
                with patch("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(side_effect=AssertionError("local only"))) as api, patch("app.plugin.infra.integration.kuaimai_cli.call", AsyncMock(side_effect=AssertionError("No ERP write"))):
                    result = await check_purchase(db, row)
                assert result["ok"] is True
                assert result["lines"][0]["cost_price"] == "10" or Decimal(result["lines"][0]["cost_price"]) == 10
                assert "supplier_groups" not in result
                assert "freight" not in result and Decimal(result["cost_total"]) == 20
                assert "address" not in result
                api.assert_not_awaited()
            finally:
                await db.rollback()
    asyncio.run(run())


def test_multiple_offers_use_actual_quantities_and_local_costs():
    lines = [{"offer_id": "A", "quantity": "1", "cost_price": "5"},
             {"offer_id": "B", "quantity": "2", "cost_price": "3.14"}]
    result = check_mapping(lines)
    assert result["ok"] and Decimal(result["cost_total"]) == Decimal("11.28")
    assert result["lines"] == lines


@pytest.mark.parametrize("goods,alert", [("9.99", False), ("10", False), ("10.01", True), (None, True)])
def test_pending_payment_amount_excludes_shipping(goods, alert):
    from app.plugin.module_order.purchase_returns import check_purchase_amount
    purchase = SimpleNamespace(trade_status="waitbuyerpay", paid_at=None, payable_shipping=Decimal("2"),
                               payable_amount=None if goods is None else Decimal(goods) + 2,
                               aftersales={}, aftersales_issue=None, aftersales_notice=None)
    check_purchase_amount(purchase, {"cost_total": "10"})
    assert bool(purchase.aftersales_issue) is alert
    assert bool(purchase.aftersales_notice) is alert
    purchase.aftersales_notice = None
    check_purchase_amount(purchase, {"cost_total": "10"})
    assert purchase.aftersales_notice is None


@pytest.mark.parametrize("change", ["refund", "cost", "mapping", "disabled"])
def test_local_failures_never_request_preview(test_client, change):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                if change == "refund":
                    row.lines = [{**row.lines[0], "refundStatus": "WAIT_SELLER_AGREE"}]
                elif change == "cost":
                    from sqlalchemy import select
                    (await db.scalar(select(ItemSkuModel).where(ItemSkuModel.sys_sku_id == 880002))).purchase_price = None
                elif change == "mapping":
                    await db.delete(await db.get(MirrorModel, "PROC-MAPPING"))
                else:
                    from sqlalchemy import select
                    (await db.scalar(select(ItemSkuModel).where(ItemSkuModel.sys_sku_id == 880002))).active_status = 0
                await db.flush()
                with patch("app.plugin.module_product.mapping.service.remote_rows", AsyncMock()) as api:
                    assert not (await check_purchase(db, row))["ok"]
                    api.assert_not_awaited()
            finally:
                await db.rollback()
    asyncio.run(run())


def test_local_mapping_saved_with_existing_variant_and_sku_id_never_guessed(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                await seed(db, True)
                catalog = ProcurementCatalog(db)
                with patch("app.plugin.infra.integration.kuaimai_cli.call", AsyncMock(side_effect=AssertionError("No ERP write"))):
                    await catalog.save_local(LocalProcurementSchema(product_id=880003, sku_code="collect-FIXTURE-0001-01", delivery_mode="dropship", cost_price="9.99", target_key="pool:880003:collect-FIXTURE-0001-01"))
                p = await db.get(CapturedProduct, 880003)
                assert p.snapshot["sku"]["variants"][0]["price"] == "9.99"
                assert p.snapshot["sku"]["variants"][0]["source_sku_id"] == "880004"
                assert (await catalog.targets("990001"))[0]["spec_id"] == "SPEC-A"
                snapshot = deepcopy(p.snapshot)
                snapshot["sku"]["variants"][0].pop("spec_id")
                p.snapshot = snapshot
                await db.flush()
                assert await catalog.targets("990001") == []
            finally:
                await db.rollback()
    asyncio.run(run())


def test_same_target_combines_quantity_but_compares_each_cost(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                row.lines = [row.lines[0], {**row.lines[0], "id": "SECOND-LINE", "num": 1}]
                await db.flush()
                result = await check_purchase(db, row)
                assert result["ok"] and Decimal(result["cost_total"]) == 30
            finally:
                await db.rollback()
    asyncio.run(run())


def test_missing_recipient_fields_block_but_masks_are_allowed():
    from app.plugin.module_order.validation import CatalogError, check_recipient

    with pytest.raises(CatalogError, match="缺少收件字段"):
        check_recipient({})


def test_mapping_failure_notifies_group_once(test_client, monkeypatch):
    from app.plugin.module_order import notification

    send = AsyncMock()
    monkeypatch.setattr(notification, "send_group", send)
    monkeypatch.setattr(notification, "route", lambda: notification.Route("business", "system", 30))
    async def run():
        async with async_db_session() as db:
            row = await seed(db)
            await db.delete(await db.get(MirrorModel, "PROC-MAPPING"))
            await db.flush()
            monkeypatch.setattr(notification, "notice_settings", lambda: SimpleNamespace(ORDER_DINGTALK_NOTIFY_ENABLED=True))
            result = await check_purchase(db, row)
            assert result["code"] == "mapping_ambiguous"
            row.state, row.reason = "paused", result["reason"]
            await db.flush()
            assert await notification.notify_one(db, None, row.sid) == "sent"
            assert await notification.notify_one(db, None, row.sid) == "skipped"
            assert send.await_count == 1 and row.sid in send.await_args.args[1] and "映射" in send.await_args.args[1]
            await db.rollback()

    asyncio.run(run())
