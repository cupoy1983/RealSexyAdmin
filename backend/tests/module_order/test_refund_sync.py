import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.model import FicRefundDetailModel, FicRefundModel
from app.plugin.module_ecommerce.fic_order.refund_sync import checkpoint, link_refunds, sync_refunds
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_order.jobs import review_segment
from app.plugin.module_order.service import OrderService


def fixture(source_id, time):
    return {
        "id": source_id, "sid": "test-sale", "userId": "test-shop", "afterSaleType": 2, "status": 9,
        "modified": int(time.timestamp() * 1000), "rawRefundMoney": "5.75",
        "items": [{"id": "refund-line", "tid": "platform-order", "numIid": "item", "skuId": "sku",
                   "rawRefundMoney": 575}],
    }


def test_refund_window_resume_unambiguous_link_and_daily_review(test_client):
    async def run():
        start = datetime(2026, 1, 1)
        now = start + timedelta(hours=12)
        async with async_db_session() as db:
            try:
                config = await OrderService(db).config()
                config.payment_start = start
                config.sync_cursor = now
                await db.flush()
                progress = await checkpoint(db, "refund")
                first, second = fixture("refund-a", start), fixture("refund-b", now)
                page = AsyncMock(return_value=([first], 1))
                with patch("app.plugin.module_ecommerce.fic_order.refund_sync.refund_page", page):
                    await sync_refunds(db, start, now)
                assert progress.completed_through == start + timedelta(hours=6)
                partial = AsyncMock(side_effect=[([second], 2), CustomException(msg="网络中断")])
                with patch("app.plugin.module_ecommerce.fic_order.refund_sync.refund_page", partial), pytest.raises(CustomException):
                    await sync_refunds(db, start, now)
                assert (await checkpoint(db, "refund")).completed_through == start + timedelta(hours=6)
                assert await db.get(FicRefundModel, "refund-b") is None
                page = AsyncMock(return_value=([first, second], 2))
                with patch("app.plugin.module_ecommerce.fic_order.refund_sync.refund_page", page):
                    await sync_refunds(db, start, now)
                assert page.call_args.args[0] == start + timedelta(hours=5, minutes=50)
                assert (await checkpoint(db, "refund")).completed_through == now
                sale = {"sid": "test-sale", "userId": "test-shop", "orders": [
                    {"id": "sale-line", "tid": "platform-order", "numIid": "item", "skuId": "sku", "num": 1},
                ]}
                await sync_sales_order(db, sale, now)
                await db.flush()
                await link_refunds(db, {"test-sale"})
                item = await db.get(FicRefundDetailModel, ("refund-b", "refund-line"))
                assert item.order_detail_id is not None
                with patch("app.plugin.module_ecommerce.fic_order.refund_sync.refund_page", page):
                    assert await review_segment(db, None, "refund_review", now)
                assert (await checkpoint(db, "refund")).completed_through == now
                assert (await checkpoint(db, "refund_review")).completed_through < now
                assert (await OrderService(db).config()).sync_cursor == now
                assert await db.scalar(select(func.count()).select_from(FicRefundModel)) == 2
                assert item.order_detail_id is not None
                assert item.platform_refund_amount == (await db.get(FicRefundModel, "refund-b")).platform_refund_amount
                sale["orders"].append({**sale["orders"][0], "id": "second-sale-line"})
                await sync_sales_order(db, sale, now)
                await db.flush()
                with patch("app.plugin.module_ecommerce.fic_order.refund_sync.refund_page", page):
                    await sync_refunds(db, start, now, review=(start, now))
                assert item.order_detail_id is None
            finally:
                await db.rollback()
    asyncio.run(run())
