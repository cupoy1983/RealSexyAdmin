import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

from app.core.database import async_db_session
from app.plugin.module_ecommerce.fic_order.model import FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order import preflight, purchase_checks
from app.plugin.module_order.model import OrderConfigModel, SourceOrderModel


def test_preflight_rotates_unchecked_orders_and_rechecks_recoverable_pauses(test_client, monkeypatch):
    now = datetime(2026, 12, 15, 2)
    preview = AsyncMock()
    monkeypatch.setattr("app.plugin.module_product.mapping.service.remote_rows", preview)
    monkeypatch.setattr(purchase_checks.kuaimai_orders, "detail", AsyncMock(return_value={
        "sid": "sales-a", "userId": "shop", "tid": "test-tid", "orders": [{"caigouCode": "native-draft"}],
    }))

    async def run():
        async with async_db_session() as db:
            db.add_all([
                OrderConfigModel(id=1, auto_purchase_enabled=True, payment_start=now - timedelta(days=1)),
                FicSyncCheckpointModel(task="refund", completed_through=now - timedelta(hours=1)),
                StoreModel(kuaimai_shop_id="shop", store_name="验收店铺", platform="test", dropship_enabled=True,
                           tags=[TagModel(tag_name="自营测试", business_type=BUSINESS_TYPE_SELF)]),
                *(SourceOrderModel(sid=sid, shop_id="shop", paid_at=now, source_status="WAIT_AUDIT", state="pending",
                                   reason="待校验", address={}, lines=[], synced_at=now)
                  for sid in ("sales-a", "sales-b")),
            ])
            await sync_sales_order(db, {"sid": "sales-a", "userId": "shop", "orders": [{"id": "child", "num": 1}]}, now)
            await db.flush()
            assert await preflight.candidates(db, now) == []
            progress = await db.get(FicSyncCheckpointModel, "refund")
            progress.completed_through = now
            await db.flush()
            assert await preflight.candidates(db, now, limit=1) == ["sales-a"]
            await preflight.preflight_one(db, "sales-a", now)
            row = await db.get(SourceOrderModel, "sales-a")
            assert row.state == "excluded" and row.validation["code"] == "excluded"
            assert row.checked_at == now
            assert await preflight.candidates(db, now) == ["sales-b"]
            other = await db.get(SourceOrderModel, "sales-b")
            other.state, other.reason = "paused", "规格成本缺失"
            other.validation = {"ok": False, "code": "cost_missing"}
            other.notification = {"state": "sent"}
            await db.flush()
            assert await preflight.candidates(db, now) == ["sales-b"]
            inspect = AsyncMock(return_value={"ok": False, "code": "cost_missing", "reason": other.reason})
            monkeypatch.setattr(preflight, "inspect_purchase", inspect)
            await preflight.preflight_one(db, "sales-b", now)
            assert other.state == "paused" and other.notification == {"state": "sent"}
            later = now + timedelta(minutes=10)
            inspect.return_value = {"ok": True, "reason": "已核价", "execution_blocks": ["等待采购能力"]}
            await preflight.preflight_one(db, "sales-b", later)
            assert other.state == "pending" and other.notification is None
            assert other.validation["execution_blocks"] == ["等待采购能力"]
            for reason in preflight.RECHECK_REASONS:
                other.state, other.reason = "paused", reason
                other.validation = other.checked_at = None
                await db.flush()
                assert "sales-b" in await preflight.candidates(db, later)
                await preflight.preflight_one(db, "sales-b", later)
                assert other.state == "pending"
            other.state, other.reason = "paused", "采购价格上涨"
            other.validation, other.checked_at = {"code": "price_increased"}, None
            await db.flush()
            assert "sales-b" not in await preflight.candidates(db, later)
            await db.rollback()

    asyncio.run(run())
    preview.assert_not_called()
