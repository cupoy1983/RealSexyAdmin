import asyncio
from datetime import datetime

from app.core.database import async_db_session
from app.plugin.module_ecommerce.fic_order.model import FicPurchaseOrderModel, FicRefundDetailModel, FicRefundModel
from app.plugin.module_ecommerce.fic_order.query import OrderFilters, order_lines, order_page
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_order.model import SourceOrderModel
from app.plugin.module_product.archive.model import SkuDeliveryModel


def test_order_processing_tabs_expand_and_filters(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                now = datetime(2026, 12, 15, 1)
                db.add(StoreModel(kuaimai_shop_id="demo-shop", store_name="示例专营店", platform="拼多多"))
                db.add(SkuDeliveryModel(sku_key="km:20:21", sku_outer_id="SELF-SKU", delivery_mode="self", updated_by=1))
                self_line = {"id": "self-child", "itemSysId": 20, "skuSysId": 21, "sysOuterId": "SELF-SKU", "num": 1}
                drop_line = {"id": "drop-child", "title": "验收商品", "outerId": "DROP-SKU", "num": 2, "payment": "4.30"}
                for sid, status, lines in (
                    ("demo-mixed", "WAIT_AUDIT", [self_line, drop_line]),
                    ("demo-closed", "CLOSED", [drop_line]),
                    ("demo-self", "WAIT_AUDIT", [self_line]),
                ):
                    await sync_sales_order(db, {"sid": sid, "userId": "demo-shop", "sysStatus": status, "source": "sys",
                                                "orders": lines, "payment": "4.30"}, now)
                    await db.flush()
                all_rows = await order_page(db, OrderFilters(shop_id="demo-shop"))
                assert all_rows["total"] == 3
                row = next(order for order in all_rows["items"] if order["sid"] == "demo-mixed")
                assert row["fulfillment"] == "mixed" and row["exception_type"] == "mixed"
                assert row["shop_name"] == "示例专营店"
                assert row["platform"] == "sys" and row["store_platform"] == "拼多多"
                order_id = int(row["id"])
                lines = (await order_lines(db, row["sid"]))["items"]
                assert {line["fulfillment"] for line in lines} == {"self", "dropship"}
                detail_id = int(next(line["id"] for line in lines if line["sku_code"] == "DROP-SKU"))
                db.add_all([
                    FicRefundModel(source_id="demo-refund", source_sid=row["sid"], order_id=order_id,
                                   aftersale_type="2", workorder_status="9", platform_refund_amount=3,
                                   source_updated_at=now, synced_at=now),
                    SourceOrderModel(sid="demo-closed", shop_id="demo-shop", source_status="CLOSED",
                                     state="excluded", reason="来源已关闭", address={}, lines=[], synced_at=now),
                ])
                await db.flush()
                db.add(FicRefundDetailModel(refund_id="demo-refund", source_line_id="demo-refund-line",
                                           order_detail_id=detail_id, platform_refund_amount=3))
                await db.flush()
                expected = {"demo-mixed", "demo-closed"}
                assert {r["sid"] for r in (await order_page(db, OrderFilters(tab="dropship", product="验收商品")))["items"]} == expected
                problems = (await order_page(db, OrderFilters(tab="exception")))["items"]
                assert [r["sid"] for r in problems] == ["demo-mixed"]
                assert problems[0]["refund_amount"] == "3.0000"
                assert (await order_lines(db, "demo-mixed"))["refunds"][0]["detail_id"] == str(detail_id)
                setting = await db.get(SkuDeliveryModel, "km:20:21")
                setting.delivery_mode = "dropship"
                await db.flush()
                assert (await order_page(db, OrderFilters(tab="exception")))["total"] == 0
            finally:
                await db.rollback()

    asyncio.run(run())


def test_order_processing_routes_require_authentication(test_client):
    for path in ("list", "options", "lines/fixture"):
        assert test_client.get(f"/ecommerce/order-processing/{path}").status_code == 401


def test_dropship_label_requires_paid_purchase_and_automatic_recheck_has_no_retry_button(test_client):
    async def run():
        async with async_db_session() as db:
            now = datetime(2026, 12, 15, 1)
            sid, shop = "paid-demo", "paid-shop"
            await sync_sales_order(db, {"sid": sid, "userId": shop, "sysStatus": "WAIT_AUDIT",
                                        "orders": [{"id": "child", "num": 1, "caigouCode": "demo"}]}, now)
            source = SourceOrderModel(sid=sid, shop_id=shop, source_status="WAIT_AUDIT", state="paused",
                                      reason="缺少采购映射", validation={"code": "mapping_missing"},
                                      address={}, lines=[], synced_at=now)
            db.add(source)

            async def row():
                await db.flush()
                return (await order_page(db, OrderFilters(shop_id=shop)))["items"][0]

            before = await row()
            assert before["fulfillment"] == "dropship" and not before["dropship_paid"]
            assert not before["can_retry"]
            source.validation = {"code": "manual_check"}
            assert (await row())["can_retry"]

            purchase = FicPurchaseOrderModel(key="demo", order_id=int(before["id"]), km_purchase_code="demo",
                                             buyer_order_no="buyer", trade_status="waitbuyerpay", synced_at=now)
            db.add(purchase)
            unpaid = await row()
            assert unpaid["dropship_unpaid"] and not unpaid["dropship_paid"]
            assert not (await order_lines(db, sid))["items"][0]["dropship_paid"]
            purchase.trade_status, purchase.paid_at = "waitsellersend", now
            paid = await row()
            assert paid["dropship_paid"] and not paid["dropship_unpaid"]
            assert (await order_lines(db, sid))["items"][0]["dropship_paid"]
            await db.rollback()

    asyncio.run(run())


def test_full_refund_settles_independently_of_erp_workorder(test_client):
    from app.plugin.module_ecommerce.fic_order.model import FicPurchaseRefundModel
    from app.plugin.module_order.model import SourceOrderModel
    from app.plugin.module_order.service import PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED

    async def run():
        async with async_db_session() as db:
            now = datetime(2026, 12, 15, 1)
            shop = "refund-demo"
            await sync_sales_order(db, {"sid": "sale", "userId": shop, "sysStatus": "CLOSED",
                                        "payment": 25, "hasRefunded": 1, "orders": [{"id": "line", "num": 1}]}, now)
            await db.flush()

            async def page(**filters):
                await db.flush()
                return await order_page(db, OrderFilters(shop_id=shop, **filters))

            order_id = int((await page())["items"][0]["id"])
            ticket = FicRefundModel(source_id="ticket", order_id=order_id, workorder_status="2", aftersale_type="1",
                                    platform_refund_amount=25, source_updated_at=now, synced_at=now)
            purchase = FicPurchaseOrderModel(key="buy", buyer_order_no="buyer", order_id=order_id,
                                             trade_status="cancel", payable_amount=14, payable_shipping=3, synced_at=now)
            source = SourceOrderModel(sid="sale", shop_id=shop, state="purchased", reason=PURCHASE_SALES_REFUND,
                                      source_status="CLOSED", lines=[], synced_at=now)
            db.add_all([ticket, purchase, source])
            await db.flush()
            refund = FicPurchaseRefundModel(refund_no="refund", purchase_key="buy", entry_ids=["line"],
                                            platform_status="waitselleragree", refunded_amount=11,
                                            refunded_shipping=3, synced_at=now)
            db.add(refund)
            assert (await page())["items"][0]["purchase_state"] == "aftersales"
            assert (await page())["items"][0]["exception_type"] == "source_changed"
            refund.platform_status = "refundsuccess"
            assert (await page(purchase_status="refund_settled"))["total"] == 1
            assert (await page(purchase_status="aftersales"))["total"] == 0
            assert (await page())["items"][0]["exception_type"] is None
            assert ticket.workorder_status == "2"
            for obj, field, value in [(refund, "refunded_shipping", 2), (ticket, "platform_refund_amount", 20),
                                      (purchase, "aftersales_issue", "待核实"), (ticket, "aftersale_type", "2"),
                                      (source, "reason", PURCHASE_SOURCE_CHANGED)]:
                old = getattr(obj, field)
                setattr(obj, field, value)
                assert (await page())["items"][0]["purchase_state"] == "aftersales"
                setattr(obj, field, old)
            ticket.workorder_status = "9"
            assert (await page())["items"][0]["purchase_state"] == "refund_settled"
            db.add(FicRefundModel(source_id="new", order_id=order_id, workorder_status="2", aftersale_type="1",
                                  source_updated_at=now, synced_at=now))
            assert (await page())["items"][0]["purchase_state"] == "aftersales"
            await db.rollback()

    asyncio.run(run())


def test_completed_sale_reopens_on_new_refund_until_the_latest_workorder_is_resolved(test_client):
    async def run():
        async with async_db_session() as db:
            now = datetime(2026, 12, 15, 1)
            sid, shop = "finished-demo", "demo-finished-shop"
            raw = {"sid": sid, "userId": shop, "sysStatus": "SELLER_SEND_GOODS", "orders": [{"id": "child", "num": 1}]}
            await sync_sales_order(db, raw, now)
            db.add(SourceOrderModel(sid=sid, shop_id=shop, source_status="SELLER_SEND_GOODS", state="purchased",
                                    reason="已核对采购", address={}, lines=[], synced_at=now))
            await db.flush()

            async def page(**filters):
                return await order_page(db, OrderFilters(shop_id=shop, **filters))

            row = (await page())["items"][0]
            order_id = int(row["id"])
            db.add(FicPurchaseOrderModel(key="ali:fixture", order_id=order_id, buyer_order_no="fixture",
                                         trade_status="success", synced_at=now))
            await db.flush()
            assert (await page())["items"][0]["purchase_state"] == "purchased"
            await sync_sales_order(db, {**raw, "sysStatus": "FINISHED"}, now)
            await db.flush()
            assert (await page(purchase_status="completed"))["total"] == 1
            for key, status, expected in (("demo-1", "2", "aftersales"), ("demo-2", "9", "completed")):
                db.add(FicRefundModel(source_id=key, source_sid=sid, order_id=order_id, platform_refund_id="demo-refund",
                                      aftersale_type="2", workorder_status=status, source_updated_at=now, synced_at=now))
                await db.flush()
                assert (await page(purchase_status=expected))["items"][0]["purchase_state"] == expected
            await db.rollback()

    asyncio.run(run())
