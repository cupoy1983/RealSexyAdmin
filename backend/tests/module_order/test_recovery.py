import asyncio
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_order.model import OrderActionModel, OrderConfigModel, PurchaseAttemptModel, SourceOrderModel
from app.plugin.module_order.recovery import OrderRecovery
from app.plugin.module_order.schema import ConfigUpdateSchema
from app.plugin.module_order.service import OrderService


async def seed(db):
    now = datetime(2026, 12, 8)
    await OrderService(db).save_config(ConfigUpdateSchema(auto_purchase_enabled=True, payment_start="2026-01-01T00:00:00+08:00"))
    db.add(StoreModel(kuaimai_shop_id="RECOVERY-FIXTURE-SHOP", store_name="验证夹具", platform="FIXTURE", dropship_enabled=True))
    row = SourceOrderModel(
        sid="RECOVERY-FIXTURE",
        shop_id="RECOVERY-FIXTURE-SHOP",
        paid_at=now,
        source_status="WAIT_AUDIT",
        state="paused",
        reason="验证夹具暂停",
        address={},
        lines=[],
        source_flags={},
        validation={"ok": True},
        synced_at=now,
        checked_at=now,
    )
    db.add(row)
    await db.flush()
    return row


def test_retry_clears_quote_audits_once_and_does_not_call_platform(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                with patch("app.plugin.infra.integration.ali1688_orders._request", side_effect=AssertionError("No platform call")):
                    assert (await OrderRecovery(db).retry(row.sid, 1))["changed"] is True
                    assert (await OrderRecovery(db).retry(row.sid, 1))["changed"] is False
                assert row.validation is None and row.checked_at is None
                assert row.state == "pending"
                assert await db.scalar(select(func.count()).select_from(OrderActionModel)) == 1
                history = await OrderRecovery(db).history(row.sid)
                assert history["actions"][0]["actor_id"] == 1
                assert history["attempts"] == []
            finally:
                await db.rollback()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["global_off", "store_off", "start_missing", "unbound", "purchased", "reconciling"])
def test_retry_cannot_bypass_gates(test_client, case):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                config = await db.get(OrderConfigModel, 1)
                if case == "global_off":
                    config.auto_purchase_enabled = False
                if case == "store_off":
                    (await db.scalar(select(StoreModel).where(StoreModel.kuaimai_shop_id == row.shop_id))).dropship_enabled = False
                if case == "start_missing":
                    config.payment_start = None
                if case in {"purchased", "reconciling"}:
                    row.state = case
                await db.flush()
                with pytest.raises(CustomException):
                    await OrderRecovery(db).retry(row.sid, 0 if case == "unbound" else 1)
                assert await db.scalar(select(func.count()).select_from(OrderActionModel)) == 0
            finally:
                await db.rollback()

    asyncio.run(run())


def test_intent_keeps_original_external_id_blocks_retry(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                row.state = "pending"
                await db.flush()
                with patch("app.plugin.module_order.recovery.purchase_gate", return_value=None):
                    attempt = await OrderRecovery(db).reserve(row.sid)
                    assert attempt.out_order_id == row.sid and attempt.active_sid == row.sid
                    assert attempt.state == "intent" and row.state == "reconciling"
                    with pytest.raises(CustomException):
                        await OrderRecovery(db).reserve(row.sid)
                with pytest.raises(CustomException):
                    await OrderRecovery(db).retry(row.sid, 1)
                history = await OrderRecovery(db).history(row.sid)
                assert "snapshot" not in history["attempts"][0]
                assert history["attempts"][0]["method"] == "system"
                # 数据库约束独立于应用检查兜底。
                with pytest.raises(IntegrityError):
                    async with db.begin_nested():
                        db.add(
                            PurchaseAttemptModel(
                                id="FIXTURE-DUPLICATE",
                                sid=row.sid,
                                active_sid=row.sid,
                                out_order_id=row.sid,
                                method="system",
                                state="intent",
                                snapshot={},
                                created_at=row.synced_at,
                                updated_at=row.synced_at,
                            )
                        )
                        await db.flush()
                attempt.state, attempt.active_sid = "closed", None
                row.state = "pending"
                await db.flush()
                with patch("app.plugin.module_order.recovery.purchase_gate", return_value=None), pytest.raises(CustomException):
                    await OrderRecovery(db).reserve(row.sid)
            finally:
                await db.rollback()

    asyncio.run(run())


def test_sync_never_resets_purchase_state(test_client):
    from unittest.mock import AsyncMock

    from test_source_sync import LockRedis

    async def run():
        async with async_db_session() as db:
            try:
                row = await seed(db)
                row.state = "reconciling"
                raw = {"sid": row.sid, "userId": row.shop_id, "payTime": int(row.paid_at.timestamp() * 1000), "sysStatus": "WAIT_AUDIT", "orders": []}
                with (
                    patch("app.plugin.module_order.service.kuaimai_orders.search", AsyncMock(return_value={"list": [raw], "hasNext": False})),
                    patch.object(OrderService, "classify", AsyncMock(return_value=("pending", "fixture"))),
                ):
                    await OrderService(db).sync(LockRedis())
                assert row.state == "reconciling"
            finally:
                await db.rollback()

    asyncio.run(run())


def test_recovery_routes_require_auth(test_client):
    assert test_client.post("/order/retry/FIXTURE").status_code == 401
    assert test_client.get("/order/history/FIXTURE").status_code == 401
