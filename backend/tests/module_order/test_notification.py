import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import SecretStr
from test_recovery import seed

from app.core.database import async_db_session
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicPurchaseOrderModel
from app.plugin.module_order.notification import notify_aftersales, notify_one, notify_unpaid, pending_ids, send_group


def config(enabled=True):
    return SimpleNamespace(ORDER_DINGTALK_NOTIFY_ENABLED=enabled, ORDER_DINGTALK_CONVERSATION_ID=SecretStr("FIXTURE-GROUP" if enabled else ""))


def test_notice_deduplicates_and_retries_only_notification(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                sender = AsyncMock()
                with patch("app.plugin.module_order.notification.notice_settings", return_value=config()), patch("app.plugin.module_order.notification.send_group", sender):
                    assert await notify_one(db, None, row.sid) == "sent"
                    assert await notify_one(db, None, row.sid) == "skipped"
                    assert sender.await_count == 1
                    for reason in ("自发与代发混合，整单暂停", "多供应商，整单暂停"):
                        row.reason = reason
                        await db.flush()
                        assert await notify_one(db, None, row.sid) == "sent"
                        assert reason in sender.await_args.args[1]
                        assert await notify_one(db, None, row.sid) == "skipped"
                        assert row.state == "paused"
                    row.reason = "映射已变化"
                    await db.flush()
                    assert await notify_one(db, None, row.sid) == "sent"
                    row.retry_version += 1
                    await db.flush()
                    sender.side_effect = RuntimeError("secret must not be recorded")
                    assert await notify_one(db, None, row.sid) == "failed"
                    assert row.state == "paused"
                    assert "secret" not in str(row.notification)
                    sender.side_effect = None
                    assert await notify_one(db, None, row.sid) == "sent"
                    assert row.notification["attempts"] == 2
                    row.state = "pending"
                    await db.flush()
                    assert await notify_one(db, None, row.sid) == "skipped"
            finally:
                await db.rollback()

    asyncio.run(run())


def test_unconfigured_notice_is_visible_without_network(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                with patch("app.plugin.module_order.notification.notice_settings", return_value=config(False)), patch("app.plugin.module_order.notification.send_group", AsyncMock()) as sender:
                    assert await notify_one(db, None, row.sid) == "blocked"
                    sender.assert_not_awaited()
                    assert row.notification["attempts"] == 0
                    assert row.state == "paused"
            finally:
                await db.rollback()

    asyncio.run(run())


def test_linked_purchase_refund_uses_only_aftersales_notice(test_client):
    from app.plugin.module_order.service import PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED
    from tests.module_order.test_ali_dispatch import ALI_ID, scenario

    async def run():
        async with async_db_session() as db:
            source, _, purchase, attempt = await scenario(db)
            source.state, source.reason = "purchased", PURCHASE_SALES_REFUND
            attempt.state, attempt.platform_order_id = "purchased", ALI_ID
            purchase.buyer_order_no = ALI_ID
            purchase.aftersales_notice = "采购退款处理中，已发货请人工拦截"
            await db.flush()
            sender = AsyncMock()
            with (patch("app.plugin.module_order.notification.notice_settings", return_value=config()),
                  patch("app.plugin.module_order.notification.send_group", sender)):
                await notify_aftersales(db, None)
                assert source.sid not in await pending_ids(db)
                assert await notify_one(db, None, source.sid) == "skipped"
                sender.assert_awaited_once()
                assert "已发货请人工拦截" in sender.await_args.args[1]

                source.reason = PURCHASE_SOURCE_CHANGED
                await db.flush()
                assert await notify_one(db, None, source.sid) == "sent"

                source.reason = PURCHASE_SALES_REFUND
                purchase.buyer_order_no = None
                await db.flush()
                assert source.sid in await pending_ids(db)
                assert await notify_one(db, None, source.sid) == "sent"
            await db.rollback()

    asyncio.run(run())


def test_group_transport_reuses_existing_application_without_fallback():
    async def run():
        response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"processQueryKey": "FIXTURE"})
        transport = AsyncMock()
        transport.__aenter__.return_value.post.return_value = response
        with (
            patch("app.plugin.module_order.notification.notice_settings", return_value=config()),
            patch("app.plugin.module_order.notification.DingtalkClient._get_v2_access_token", AsyncMock(return_value="FIXTURE-TOKEN")),
            patch("app.plugin.module_order.notification.httpx.AsyncClient", return_value=transport),
        ):
            await send_group(None, "FIXTURE")
            args = transport.__aenter__.return_value.post.call_args.kwargs
            assert args["json"]["openConversationId"] == "FIXTURE-GROUP"
            assert args["json"]["msgKey"] == "sampleText"

    asyncio.run(run())


def test_unpaid_purchase_notifies_at_discovery_and_once_overdue(test_client):
    async def run():
        now = datetime(2026, 12, 15, 3)
        async with async_db_session() as db:
            sale = FicOrderModel(sid="notice-test", shop_id="test-shop", synced_at=now)
            db.add(sale)
            await db.flush()
            row = FicPurchaseOrderModel(
                key="notice-test", order_id=sale.id, trade_status="waitbuyerpay", unpaid_since_at=now,
                synced_at=now, payable_amount=21, payable_shipping=3,
            )
            db.add(row)
            await db.flush()
            sender = AsyncMock()
            settings = config()
            settings.ORDER_DROPSHIP_PURCHASES_URL = ""
            with (
                patch("app.plugin.module_order.notification.notice_settings", return_value=settings),
                patch("app.plugin.module_order.notification.send_group", sender),
            ):
                assert await notify_unpaid(db, None, now) == 1
                assert "商品款 18.00" in sender.await_args.args[-1]
                overdue = now + timedelta(minutes=30)
                assert await notify_unpaid(db, None, overdue) == 0
                row.synced_at = overdue
                await db.flush()
                assert await notify_unpaid(db, None, overdue) == 1
                assert "超过 30 分钟 1 笔" in sender.await_args.args[-1]
                assert await notify_unpaid(db, None, overdue) == 0
            await db.rollback()

    asyncio.run(run())
