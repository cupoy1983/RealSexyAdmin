import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.database import async_db_session
from app.plugin.module_ecommerce.fic_order import purchase_sync
from app.plugin.module_ecommerce.fic_order.model import (
    FicOrderDetailModel, FicOrderModel, FicPurchaseDetailModel, FicPurchaseOrderModel, FicPurchaseRefundModel,
    FicRefundDetailModel, FicRefundModel, FicSyncCheckpointModel,
)
from app.plugin.module_ecommerce.fic_order.purchase_aftersales import suggest_action
from app.plugin.module_ecommerce.fic_order.purchase_lookup import PurchaseLookupError, check_existing_purchase
from app.plugin.module_ecommerce.fic_order.query import OrderFilters, order_page
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order import purchase_cancellation
from app.plugin.module_order.purchase_draft import build_draft_plan
from app.plugin.module_product.mapping.procurement import CatalogError


def test_linked_purchase_refresh_is_idempotent_and_preserves_external_identity(test_client, monkeypatch):
    purchase_id = 2**53 + 1
    find = AsyncMock(return_value={"success": True, "list": [{
        "id": purchase_id, "code": "purchase-test", "sourceOrderId": "sales-tid",
        "sourceId": "purchase-sale",
        "totalAmount": 1330, "status": "GOODS_NOT_ARRIVED",
    }]})
    details = AsyncMock(return_value={"success": True, "list": [{
        "purchaseOrderId": purchase_id, "sysItemId": 31, "sysSkuId": 32,
        "outerId": "DEMO-SKU", "count": 2, "amount": 1330, "outSid": "out-test", "templateName": "圆通速递",
    }]})
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_code", find)
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_details", details)
    buyer_view = AsyncMock()
    monkeypatch.setattr(purchase_sync.ali1688_orders, "detail", buyer_view)

    async def run():
        async with async_db_session() as db:
            now = datetime(2026, 12, 15, 1)
            db.add(StoreModel(kuaimai_shop_id="purchase-shop", store_name="验收店铺", platform="test", tags=[
                TagModel(tag_name="验收负责人", business_type=BUSINESS_TYPE_SELF),
            ]))
            raw = {
                "sid": "purchase-sale", "userId": "purchase-shop", "orders": [{
                    "id": "purchase-child", "num": 2, "itemSysId": 31, "skuSysId": 32,
                    "caigouCode": "purchase-test",
                }],
            }
            await sync_sales_order(db, raw, now)
            await db.flush()
            sale = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == "purchase-sale"))
            assert sale.id not in await purchase_sync.due_purchase_orders(db, now)
            assert sale.id not in await purchase_sync.due_shipment_orders(db)
            assert await purchase_sync.sync_purchases_for_order(db, sale.id, now) == {"kuaimai": 1, "buyer": 0}
            assert sale.id not in await purchase_sync.due_purchase_orders(db, now + timedelta(minutes=5))
            shipped = now + timedelta(minutes=1)
            millis = int(shipped.replace(tzinfo=UTC).timestamp() * 1000)
            await sync_sales_order(db, {**raw, "sysStatus": "SELLER_SEND_GOODS", "outSid": "out-test",
                                        "updTime": millis, "consignTime": millis}, shipped)
            await db.flush()
            assert sale.id in await purchase_sync.due_shipment_orders(db)
            await purchase_sync.sync_purchases_for_order(db, sale.id, shipped, shipment=True)
            assert sale.id not in await purchase_sync.due_shipment_orders(db)
            key = f"km:{purchase_id}"
            header = await db.get(FicPurchaseOrderModel, key)
            assert header.buyer_order_no is None and header.booked_amount == Decimal("13.30")
            assert header.km_external_code == "purchase-sale" and header.source_platform_order_no == "sales-tid"
            row = (await db.scalars(select(FicPurchaseDetailModel).where(FicPurchaseDetailModel.purchase_key == key))).one()
            assert row.sale_detail_id is not None and row.quantity == 2
            assert row.tracking_no == "out-test" and row.logistics_company == "圆通速递"
            page = await order_page(db, OrderFilters(purchase_no="purchase-test"))
            assert page["total"] == 1 and page["items"][0]["has_linked_purchase"]
            await db.rollback()

    asyncio.run(run())
    details.assert_awaited_with(str(purchase_id))
    buyer_view.assert_not_called()


def test_unpaid_purchase_only_reads_linked_1688_and_leaves_queue_after_payment(test_client, monkeypatch):
    from tests.module_order.test_ali_dispatch import KM_ID, NOW, scenario

    buyer = "990099"
    lookup = AsyncMock(return_value={"success": True, "result": {"baseInfo": {
        "idOfStr": buyer, "sellerOrder": False, "buyerLoginId": "fixture",
        "status": "waitsellersend", "payTime": "20261218144535" "000+0800",
    }}})
    km = AsyncMock(side_effect=AssertionError("付款查询只读取 1688 买家详情"))
    monkeypatch.setattr(purchase_sync.ali1688_orders, "detail", lookup)
    monkeypatch.setattr(purchase_sync, "read_linked_purchase", km)
    monkeypatch.setattr(purchase_sync, "sync_buyer_refunds", km)

    async def run():
        async with async_db_session() as db:
            source, _, purchase, attempt = await scenario(db)
            purchase.buyer_order_no = attempt.platform_order_id = buyer
            purchase.trade_status = "waitbuyerpay"
            attempt.state = "purchased"
            attempt.snapshot = {**attempt.snapshot, "buyer_login": "fixture"}
            await db.flush()
            age = timedelta(seconds=30)
            now = NOW + age
            assert await purchase_sync.due_unpaid_purchases(db, NOW, age) == []
            assert await purchase_sync.due_unpaid_purchases(db, now, age) == [("km:" + KM_ID, purchase.order_id)]
            assert purchase.order_id not in await purchase_sync.due_purchase_orders(db, now)
            await purchase_sync.sync_purchase_payment(db, purchase.key, purchase.order_id, now, age)
            assert purchase.paid_at and purchase.trade_status == "waitsellersend"
            await db.flush()
            assert await purchase_sync.due_unpaid_purchases(db, now + age * 30, age) == []
            sale = await db.get(FicOrderModel, purchase.order_id)
            sale.refund_status = "IN_PROGRESS"
            await db.flush()
            assert sale.id in await purchase_sync.due_purchase_orders(db, now + age * 30)
            await db.rollback()

    asyncio.run(run())
    lookup.assert_awaited_once_with(buyer)
    km.assert_not_called()


def test_purchase_aftersales_requires_proof_of_scope_and_payment():
    sale = SimpleNamespace(refund_status="IN_PROGRESS")
    refund = SimpleNamespace(workorder_status="4")
    purchase = SimpleNamespace(buyer_order_no="123", trade_status="waitbuyerpay", paid_at=None, total_paid=None)
    assert "可尝试取消" in suggest_action(sale, purchase, refund, covers_sale=True)
    assert "部分金额" in suggest_action(sale, purchase, refund, covers_sale=False)
    purchase.buyer_order_no = None
    assert "核实 1688 交易号" in suggest_action(sale, purchase, refund, covers_sale=True)
    refund.workorder_status = "10"
    assert "继续原采购" in suggest_action(sale, purchase, refund, covers_sale=True)


def test_refund_reads_only_the_linked_trade_and_never_counts_payable_as_paid(test_client, monkeypatch):
    now = datetime(2026, 12, 15, 2)
    buyer_view = {"success": True, "result": {
        "baseInfo": {"idOfStr": "123", "sellerOrder": False, "buyerLoginId": "fixture",
                     "status": "waitsellersend", "payTime": now.replace(tzinfo=UTC).strftime("%Y%m%d%H%M%S%f%z"),
                     "totalAmount": 9},
        "productItems": [{"refundIdForAs": "TQ21"}],
    }}
    upstream = {"result": {"opOrderRefundModelDetail": {
        "refundId": "TQ21", "orderId": 123, "status": "refundsuccess",
        "refundPayment": 700, "refundCarriage": 100, "orderEntryIdList": [42],
    }}}
    fetch = AsyncMock(return_value=upstream)
    monkeypatch.setattr(purchase_sync.ali1688_orders, "refund_detail", fetch)

    async def run():
        async with async_db_session() as db:
            sale = FicOrderModel(sid="refund-fixture", shop_id="test-shop", synced_at=now)
            db.add(sale)
            await db.flush()
            purchase = FicPurchaseOrderModel(key="test-purchase", order_id=sale.id, buyer_order_no="123", synced_at=now)
            db.add(purchase)
            purchase_sync.apply_buyer_view(purchase, "123", buyer_view, now=now)
            await db.flush()
            assert purchase.payable_amount == Decimal(9) and purchase.total_paid is None and purchase.paid_at == now
            await purchase_sync.sync_buyer_refunds(db, purchase, buyer_view, now)
            await purchase_sync.sync_buyer_refunds(db, purchase, buyer_view, now)
            row = (await db.scalars(select(FicPurchaseRefundModel).where(FicPurchaseRefundModel.purchase_key == purchase.key))).one()
            assert row.entry_ids == ["42"] and row.refunded_amount == Decimal(7) and row.refunded_shipping == Decimal(1)
            await db.rollback()

    asyncio.run(run())
    assert all(call.args == ("TQ21",) for call in fetch.await_args_list)


def test_purchase_refund_display_uses_confirmed_amounts_only(test_client):
    from app.plugin.module_ecommerce.fic_order.controller import _refund_detail

    async def run():
        async with async_db_session() as db:
            now = datetime(2026, 12, 17)
            sale = FicOrderModel(sid="display-fixture", shop_id="demo", synced_at=now)
            db.add(sale)
            await db.flush()
            purchase = FicPurchaseOrderModel(key="display-test", order_id=sale.id, buyer_order_no="123", synced_at=now)
            db.add(purchase)
            await db.flush()
            raw = dict(refundId="TQ22", orderId=123, status="waitselleragree", applyPayment=1234,
                       applyCarriage=150, refundPayment=1234, refundCarriage=150)
            await purchase_sync._store_refund(db, purchase, raw, now, "TQ22")
            row = await db.get(FicPurchaseRefundModel, "TQ22")
            assert row.refunded_amount is None and row.refunded_shipping is None
            pending = _refund_detail(row)
            assert [pending[f"applied_{k}"] for k in ("amount", "shipping", "total")] == ["12.34", "1.50", "13.84"]
            assert all(pending[f"refunded_{k}"] is None for k in ("amount", "shipping", "total"))
            raw.update(status="refundsuccess", refundPayment=1000, refundCarriage=None)
            await purchase_sync._store_refund(db, purchase, raw, now, "TQ22")
            assert _refund_detail(row)["refunded_total"] is None and row.refunded_shipping is None
            raw.update(refundCarriage=0)
            await purchase_sync._store_refund(db, purchase, raw, now, "TQ22")
            result = _refund_detail(row)
            assert [result[f"refunded_{k}"] for k in ("amount", "shipping", "total")] == ["10.00", "0.00", "10.00"]
            await db.rollback()

    asyncio.run(run())


def test_cancel_reservation_requires_full_refund_and_is_unique(test_client, monkeypatch):
    now = datetime(2026, 12, 15, 2)
    read_sale = AsyncMock(return_value={"userId": "6", "isRefund": 1, "orders": [{"id": "original-line"}]})
    read_purchase = AsyncMock(return_value={"success": True, "result": {
        "baseInfo": {"idOfStr": "79", "buyerLoginId": "fixture", "sellerOrder": False, "status": "waitbuyerpay"},
    }})
    monkeypatch.setattr(purchase_cancellation, "utcnow", lambda: now)
    monkeypatch.setattr(purchase_cancellation.kuaimai_orders, "detail", read_sale)
    monkeypatch.setattr(purchase_cancellation.ali1688_orders, "detail", read_purchase)

    async def run():
        async with async_db_session() as db:
            sale = FicOrderModel(sid="cancel-sale", shop_id="6", paid_amount=10, synced_at=now)
            db.add_all([sale, FicSyncCheckpointModel(task="refund", completed_through=now)])
            await db.flush()
            line = FicOrderDetailModel(order_id=sale.id, source_detail_id="original-line", quantity=1, product_snapshot={})
            refund = FicRefundModel(source_id="cancel-refund", order_id=sale.id, aftersale_type="2",
                                    workorder_status="4", platform_refund_amount=5, source_updated_at=now, synced_at=now)
            purchase = FicPurchaseOrderModel(key="cancel-test", order_id=sale.id, buyer_order_no="79",
                                           trade_status="waitbuyerpay", synced_at=now)
            db.add_all([line, refund, purchase])
            await db.flush()
            db.add(FicRefundDetailModel(refund_id=refund.source_id, source_line_id="line", order_detail_id=line.id))
            await db.flush()
            assert await purchase_cancellation.reserve_cancellation(db, purchase.key) is None
            read_sale.assert_not_awaited()
            refund.platform_refund_amount = Decimal(10)
            await db.flush()
            assert await purchase_cancellation.reserve_cancellation(db, purchase.key) == "79"
            assert purchase.cancel_sales_refund_id == "cancel-refund"
            assert await purchase_cancellation.reserve_cancellation(db, purchase.key) is None
            await db.rollback()

    asyncio.run(run())
    read_purchase.assert_awaited_once_with("79")


def test_external_purchase_number_is_a_collision_check_not_a_reuse_decision(monkeypatch):
    purchase = {"id": 7, "code": "fixture-buy", "sourceId": "11", "status": "WAIT_VERIFY"}
    find = AsyncMock(side_effect=[
        {"success": True, "total": 0},
        {"success": True, "total": 1, "list": [purchase]},
        {"success": True, "total": 2, "list": [purchase, {**purchase, "id": 8, "status": "GOODS_CLOSED"}]},
    ])
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_external_code", find)
    sale = {"sid": "11", "orders": [{"id": "a"}]}
    assert asyncio.run(check_existing_purchase(sale)) is None
    entry = asyncio.run(check_existing_purchase(sale))
    assert entry.evidence == "external_code" and not entry.same_items
    with pytest.raises(PurchaseLookupError, match="多张"):
        asyncio.run(check_existing_purchase(sale))


def test_reuse_requires_same_erp_identity_and_total_quantity(monkeypatch):
    purchase = {"id": 7, "sourceId": "11", "sourceOrderId": "44", "code": "fixture-buy", "status": "WAIT_VERIFY"}
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_external_code", AsyncMock(return_value={
        "success": True, "total": "1", "list": [purchase],
    }))
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_code", AsyncMock(return_value={
        "success": True, "total": 1, "list": [purchase],
    }))
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_details", AsyncMock(return_value={
        "success": True, "list": [{"purchaseOrderId": 7, "sysItemId": 13, "sysSkuId": 14, "count": 3}],
    }))
    line = {"id": "a", "caigouCode": "fixture-buy", "itemSysId": 13, "skuSysId": 14, "num": 1}
    sale = {"sid": "11", "tid": "44", "orders": [line, {**line, "id": "b", "num": 2}]}
    assert asyncio.run(check_existing_purchase(sale)).same_items
    sale["orders"][1]["num"] = 3
    assert not asyncio.run(check_existing_purchase(sale)).same_items


def test_draft_plan_keeps_exact_sid_and_separate_platform_order_number():
    sale = {"sid": "00123", "tid": "678", "orders": [{"tid": "678"}, {"tid": "678"}]}
    line = {"sku_code": "TEST-1", "offer_id": "88", "spec_id": "spec", "cost_price": "1.07", "quantity": "2"}
    assert build_draft_plan(sale, [line, line]) == {
        "outer_code": "00123", "source_order_id": "678", "status": "WAIT_VERIFY",
        "sku_count": 1, "quantity": 4, "cost_total": "4.28",
    }
    sale["orders"][1]["tid"] = "679"
    with pytest.raises(CatalogError, match="多个销售平台单号"):
        build_draft_plan(sale, [line])


def test_closed_purchase_history_does_not_hide_the_only_linked_current_draft(monkeypatch):
    active = {"id": 7, "sourceId": "11", "sourceOrderId": "44",
              "code": "current-draft", "status": "WAIT_VERIFY"}
    closed = {**active, "id": 8, "code": "old-closed", "status": "GOODS_CLOSED"}
    response = {"success": True, "total": 2, "list": [active, closed]}
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_external_code", AsyncMock(return_value=response))
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_by_code", AsyncMock(return_value={
        "success": True, "total": 1, "list": [active],
    }))
    monkeypatch.setattr(purchase_sync.KuaimaiClient, "purchase_details", AsyncMock(return_value={
        "success": True, "list": [{"purchaseOrderId": 7, "sysItemId": 13, "sysSkuId": 14, "count": 1}],
    }))
    sale = {"sid": "11", "tid": "44", "orders": [
        {"id": "line", "caigouCode": "current-draft", "itemSysId": 13, "skuSysId": 14, "num": 1},
    ]}
    result = asyncio.run(check_existing_purchase(sale))
    assert result.same_items and result.closed_history == 1
    closed["status"] = "WAIT_VERIFY"
    with pytest.raises(PurchaseLookupError, match="多张有效"):
        asyncio.run(check_existing_purchase(sale))


def test_draft_supplier_message_excludes_unmarked_staff_notes():
    sale = {
        "sid": "123", "tid": "678", "orders": [{"tid": "678"}],
        "buyerMessage": "请避开周末",
        "sellerMemo": "内部处理信息\n【代发】请勿放赠品【内部】复核\n普通备注\n【代发】外箱加固",
    }
    line = {"sku_code": "TEST-1", "offer_id": "88", "spec_id": "spec", "cost_price": "1.07", "quantity": "2"}
    plan = build_draft_plan(sale, [line], standard_message="出库前检查包装")
    assert plan["supplier_message"] == "请避开周末\n请勿放赠品\n外箱加固\n出库前检查包装"


@pytest.mark.parametrize("case", ["paid_price", "no_payment_time", "refund_issue", "separate_notice"])
def test_confirmed_payment_only_resolves_price_increase(case):
    price = purchase_sync.PURCHASE_PRICE_INCREASE_PREFIX + "货款高于成本，请暂停付款并核对"
    issue = "采购退款查询失败，请核实平台状态" if case == "refund_issue" else price
    notice = "另一条采购通知" if case == "separate_notice" else issue
    row = FicPurchaseOrderModel(buyer_order_no="123", aftersales_issue=issue, aftersales_notice=notice,
                               aftersales={"message": issue, "resolutions": [{"note": "历史说明"}]})
    base = {"idOfStr": "123", "sellerOrder": False, "buyerLoginId": "fixture", "status": "waitsellersend"}
    if case != "no_payment_time":
        base["payTime"] = "20261218144535" "000+0800"
    response = {"success": True, "result": {"baseInfo": base}}

    purchase_sync.apply_buyer_view(row, "123", response)
    purchase_sync.apply_buyer_view(row, "123", response)

    if case in {"paid_price", "separate_notice"}:
        assert row.paid_at and row.aftersales_issue is None
        assert row.aftersales_notice == (notice if case == "separate_notice" else None)
        assert row.aftersales["resolutions"][0]["note"] == "历史说明"
        assert len(row.aftersales["resolutions"]) == 2
        assert row.aftersales["resolutions"][1]["actor"] is None
        assert row.aftersales["resolutions"][1]["issue"] == price
    else:
        assert row.aftersales_issue == issue and row.aftersales_notice == notice
        assert len(row.aftersales["resolutions"]) == 1


def test_buyer_view_seals_only_complete_recipient_mobile():
    from app.utils.crypto_util import CryptoUtil
    from app.core.exceptions import CustomException

    mobile = "13" + "0" * 9
    base = {"idOfStr": "123", "sellerOrder": False, "buyerLoginId": "fixture",
            "buyerContact": {"mobile": mobile}, "receiverInfo": {}}
    result = {"baseInfo": base, "nativeLogistics": {"mobile": "13****"}}
    response = {"success": True, "result": result}
    row = FicPurchaseOrderModel(buyer_order_no="123")
    purchase_sync.apply_buyer_view(row, "123", response)
    assert row.receiver_mobile_encrypted is None
    base["receiverInfo"]["toMobile"] = mobile
    with pytest.raises(CustomException):
        purchase_sync.apply_buyer_view(row, "999", response)
    assert row.receiver_mobile_encrypted is None
    result["nativeLogistics"]["mobile"] = "15" + "0" * 9
    with pytest.raises(CustomException):
        purchase_sync.apply_buyer_view(row, "123", response)
    assert row.receiver_mobile_encrypted is None
    result["nativeLogistics"].clear()
    purchase_sync.apply_buyer_view(row, "123", response)
    cipher = row.receiver_mobile_encrypted
    assert cipher and cipher != mobile and CryptoUtil.decrypt(cipher) == mobile
    base["receiverInfo"].clear()
    result["nativeLogistics"]["mobile"] = "13****"
    purchase_sync.apply_buyer_view(row, "123", response)
    assert row.receiver_mobile_encrypted == cipher
    result["nativeLogistics"]["mobile"] = mobile
    assert purchase_sync.receiver_mobile(result) == mobile
