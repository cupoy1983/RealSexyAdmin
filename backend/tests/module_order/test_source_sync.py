import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.model import FicOrderDetailModel, FicOrderModel
from app.plugin.module_order.model import SourceOrderModel
from app.plugin.module_order.schema import ConfigUpdateSchema
from app.plugin.module_order.service import MANUAL_SYNC_COOLDOWN_MESSAGE, OrderService, has_consignment, purchase_gate
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SkuDeliveryModel


class LockRedis:
    def __init__(self):
        self.values = {}
        self.seconds = 0

    async def set(self, key, value, *, nx=False, ex):
        if nx and await self.exists(key):
            return False
        self.values[key] = (value, self.seconds + ex)
        return True

    async def exists(self, key):
        return key in self.values and self.values[key][1] > self.seconds

    async def eval(self, script, size, key, token):
        if await self.exists(key) and self.values[key][0] == token:
            del self.values[key]
            return 1
        return 0


def source(sid="FIXTURE-ORDER"):
    return {"sid": sid, "userId": "FIXTURE-SHOP", "sysStatus": "WAIT_AUDIT", "unifiedStatus": "WAIT_SEND_GOODS",
            "payTime": 1796083200000, "isCancel": 0, "isRefund": 0,
            "orders": [{"id": "FIXTURE-LINE", "itemSysId": 880001, "skuSysId": 880002,
                        "sysOuterId": "FIXTURE-SKU", "num": 1, "refundStatus": "NO_REFUND"}]}


async def seed(db, mode="dropship"):
    item = ItemModel(sys_item_id=880001, outer_id="FIXTURE-ITEM", title="验证夹具")
    db.add(item)
    await db.flush()
    db.add(ItemSkuModel(item_id=item.id, sys_sku_id=880002, sku_outer_id="FIXTURE-SKU", properties_name="默认"))
    db.add(SkuDeliveryModel(sku_key="km:880001:880002", sku_outer_id="FIXTURE-SKU", delivery_mode=mode, updated_by=1))
    await db.flush()


@pytest.mark.parametrize("mode,expected", [("self", "self_fulfilled"), ("dropship", "pending"), ("unset", "pending")])
def test_classify_local_modes(test_client, mode, expected):
    async def run():
        async with async_db_session() as db:
            try:
                await seed(db, mode)
                assert (await OrderService(db).classify(source(), datetime(2026, 1, 1)))[0] == expected
            finally:
                await db.rollback()
    asyncio.run(run())


@pytest.mark.parametrize("change,expected", [
    ({"isCancel": 1}, "excluded"), ({"payTime": None}, "excluded"),
    ({"unifiedStatus": "SELLER_SEND_GOODS"}, "excluded"),
    ({"isRefund": 1}, "paused"), ({"orders": []}, "paused"), ({"sysStatus": "UNKNOWN"}, "paused"),
])
def test_source_filters(test_client, change, expected):
    async def run():
        async with async_db_session() as db:
            try:
                assert (await OrderService(db).classify({**source(), **change}, datetime(2026, 1, 1)))[0] == expected
            finally:
                await db.rollback()
    asyncio.run(run())


def test_manual_sync_cooldown_does_not_block_scheduled_sync(test_client, monkeypatch):
    async def run():
        async with async_db_session() as db:
            service = OrderService(db)
            now = datetime(2026, 12, 18, 2)
            await service.save_config(ConfigUpdateSchema(
                auto_purchase_enabled=False, payment_start="2026-12-18T08:00:00+08:00",
            ))
            redis = LockRedis()
            fetch = AsyncMock(return_value={"list": [], "hasNext": False})
            monkeypatch.setattr("app.plugin.module_order.service.kuaimai_orders.search", fetch)

            assert await service.sync(redis, manual=True, now=now) == {"count": 0}
            assert fetch.await_count == 2
            redis.seconds = 59
            assert (await service.sync(redis, manual=True, now=now + timedelta(seconds=59)))["skipped"] == MANUAL_SYNC_COOLDOWN_MESSAGE
            assert fetch.await_count == 2
            assert await service.sync(redis, now=now + timedelta(seconds=59)) == {"count": 0}
            assert fetch.await_count == 4
            redis.seconds = 60
            assert await service.sync(redis, manual=True, now=now + timedelta(seconds=60)) == {"count": 0}
            assert fetch.await_count == 6
            await db.rollback()

    asyncio.run(run())


def test_sync_pages_dedup_rollback_and_switch_independence(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                service = OrderService(db)
                config = await service.save_config(ConfigUpdateSchema(auto_purchase_enabled=False, payment_start="2026-01-01T00:00:00+08:00"))
                await seed(db)
                calls = []
                async def search(start, end, page, **options):
                    calls.append((start, page, options))
                    raw = source()
                    second_round = not options["initial"]
                    raw.update(payment="9.50" if second_round else "8.50", sysStatus="SELLER_SEND_GOODS" if second_round else "WAIT_AUDIT")
                    raw["orders"][0]["payment"] = "4.50" if second_round else "3.50"
                    raw["orders"].append({**raw["orders"][0], "id": "FIXTURE-SAME-SKU", "payment": "5.00"})
                    return {"list": [] if options["cancelled"] else [raw], "hasNext": False if options["cancelled"] else page == 1}
                redis = LockRedis()
                with patch("app.plugin.module_order.service.kuaimai_orders.search", search):
                    await service.sync(redis)
                    assert len(calls) == 3
                    assert calls[0][2]["initial"] is True
                    assert await db.scalar(select(func.count()).select_from(SourceOrderModel)) == 1
                    assert (await db.get(SourceOrderModel, "FIXTURE-ORDER")).state == "pending"
                    assert config.auto_purchase_enabled is False  # 关闭自动采购不停止同步。
                    await service.sync(redis)
                    assert calls[-1][2]["initial"] is False
                    order = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == "FIXTURE-ORDER"))
                    assert order.erp_status == "SELLER_SEND_GOODS"
                    assert order.paid_amount == Decimal("9.50")
                    assert await db.scalar(select(func.count()).select_from(FicOrderModel)) == 1
                    items = (await db.scalars(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == order.id))).all()
                    assert {item.source_detail_id: item.paid_amount for item in items} == {
                        "FIXTURE-LINE": Decimal("4.50"), "FIXTURE-SAME-SKU": Decimal("5.00"),
                    }
                    assert all(item.sku_code == "FIXTURE-SKU" for item in items)
                cursor = config.sync_cursor
                async def fail_second_page(start, end, page, **options):
                    if page == 2:
                        raise CustomException(msg="fixture failure")
                    return {"list": [source("FIXTURE-ROLLBACK")], "hasNext": True}
                with patch("app.plugin.module_order.service.kuaimai_orders.search", fail_second_page), pytest.raises(CustomException):
                    await service.sync(redis)
                assert await db.get(SourceOrderModel, "FIXTURE-ROLLBACK") is None
                assert await db.scalar(select(FicOrderModel.id).where(FicOrderModel.sid == "FIXTURE-ROLLBACK")) is None
                assert (await service.config()).sync_cursor == cursor
                resumed_starts = []

                async def resumed(start, end, page, **options):
                    resumed_starts.append(start)
                    return {"list": [] if options["cancelled"] else [source("FIXTURE-ROLLBACK")], "hasNext": False}

                with patch("app.plugin.module_order.service.kuaimai_orders.search", resumed):
                    await service.sync(redis)
                    await service.sync(redis)
                assert resumed_starts[0] == cursor - timedelta(minutes=10)
                assert await db.scalar(select(func.count()).select_from(FicOrderModel)) == 2
                assert await db.scalar(select(func.count()).select_from(FicOrderDetailModel)) == 3
                assert not await redis.exists("order:sync:lock")
            finally:
                await db.rollback()
    asyncio.run(run())


def test_purchase_gates():
    config = SimpleNamespace(auto_purchase_enabled=False, payment_start=datetime(2026, 1, 1))
    store = SimpleNamespace(is_deleted=False, dropship_enabled=True)
    now = datetime(2026, 12, 7, 1, tzinfo=UTC)
    assert "总开关" in purchase_gate(config, store, now)
    config.auto_purchase_enabled = True
    assert purchase_gate(config, store, now) is None
    assert "时段外" in purchase_gate(config, store, now.replace(hour=10))
    store.dropship_enabled = False
    assert "单店" in purchase_gate(config, store, now)


def test_waiting_order_with_erp_default_consignment_time_is_not_shipped(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                await seed(db)
                raw=source()
                raw['orders'][0].update(sysStatus='WAIT_AUDIT', unifiedStatus='WAIT_SEND_GOODS', sysConsigned=0, consignTime=946656000000)
                assert (await OrderService(db).classify(raw,datetime(2026,1,1)))[0]=='pending'
            finally:
                await db.rollback()
    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"consignTime": 1796083200000}, {"sysConsigned": 1}, {"sysConsigned": "2"},
    {"sysConsigned": None}, {"sysStatus": "UNKNOWN"}, {"unifiedStatus": "SELLER_SEND_GOODS"},
])
def test_consignment_default_exception_requires_explicit_waiting_state(change):
    line = {"sysStatus": "WAIT_AUDIT", "unifiedStatus": "WAIT_SEND_GOODS",
            "sysConsigned": 0, "consignTime": 946656000000}
    assert has_consignment({**line, **change}) is True


def test_routes_require_auth(test_client):
    for method, path in [("get", "/order/config"), ("get", "/ecommerce/order-processing/list"), ("post", "/order/sync"),
                         ("get", "/order/polling"), ("put", "/order/polling")]:
        assert getattr(test_client, method)(path).status_code == 401


def test_job_uses_trusted_interval_without_code_exec():
    from app.plugin.module_order.jobs import (
        dispatch_orders, notify_orders, order_lifespan, regular_poll, review_orders, review_refunds,
    )
    async def run():
        with patch("app.core.ap_scheduler.scheduler.add_job") as add:
            async with order_lifespan(None):
                pass
            assert [call.args[0] for call in add.call_args_list] == [
                regular_poll, regular_poll, regular_poll, regular_poll, review_orders, review_refunds,
                notify_orders, dispatch_orders,
            ]
            schedule = add.call_args_list[0].args[1]
            beijing = ZoneInfo("Asia/Shanghai")
            assert schedule.get_next_fire_time(None, datetime(2026, 1, 1, 17, 31, tzinfo=beijing)).hour == 18
            assert schedule.get_next_fire_time(None, datetime(2026, 1, 1, 9, 1, tzinfo=beijing)).minute == 10
            for call in add.call_args_list:
                assert call.kwargs["max_instances"] == 1
    asyncio.run(run())


def test_custom_polling_controls_regular_schedule(monkeypatch):
    from contextlib import asynccontextmanager

    from app.plugin.module_order import jobs

    async def run():
        exists = AsyncMock(side_effect=[1, 0])

        @asynccontextmanager
        async def redis_connection(*args, **kwargs):
            yield SimpleNamespace(exists=exists)

        sync = AsyncMock()
        monkeypatch.setattr(jobs.Redis, "from_url", redis_connection)
        monkeypatch.setattr(jobs, "sync_orders", sync)
        await jobs.regular_poll(jobs.JOB_ID)
        sync.assert_not_awaited()
        await jobs.regular_poll(jobs.JOB_ID)
        sync.assert_awaited_once()
        assert [call.args for call in exists.await_args_list] == [(jobs.POLL_INTERVAL_KEY,)] * 2

    asyncio.run(run())


def test_custom_poll_cancels_if_lock_is_lost(monkeypatch):
    from redis.exceptions import LockNotOwnedError

    from app.plugin.module_order import jobs

    async def run():
        stopped = asyncio.Event()

        async def cycle(_seconds):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(jobs, "custom_poll_cycle", cycle)
        monkeypatch.setattr(jobs, "POLL_RENEW_SECONDS", 0)
        extend = AsyncMock(side_effect=LockNotOwnedError)
        with pytest.raises(LockNotOwnedError):
            await jobs.run_locked_poll(SimpleNamespace(extend=extend))
        extend.assert_awaited_once_with(jobs.POLL_LOCK_SECONDS, replace_ttl=True)
        assert stopped.is_set()

    asyncio.run(run())


def test_custom_cycle_runs_purchase_followups_at_configured_interval(monkeypatch):
    from app.plugin.module_order import jobs

    for job in ("sync_orders", "sync_sales_refunds", "preflight_orders", "dispatch_orders", "audit_orders"):
        monkeypatch.setattr(jobs, job, AsyncMock())
    purchase_followup = AsyncMock(return_value="skipped")

    @jobs.watch("采购同步")
    async def sync_purchases(*, age):
        return await purchase_followup(age=age)

    monkeypatch.setattr(jobs, "sync_purchases", sync_purchases)
    asyncio.run(jobs.custom_poll_cycle(30))
    jobs.sync_orders.assert_awaited_once_with()
    jobs.audit_orders.assert_awaited_once_with()
    purchase_followup.assert_awaited_once_with(age=timedelta(seconds=30))


def test_custom_cycle_continues_purchase_followups_if_dispatch_fails(monkeypatch):
    from app.plugin.module_order import jobs

    for job in ("sync_orders", "sync_sales_refunds", "preflight_orders", "sync_purchases", "audit_orders"):
        monkeypatch.setattr(jobs, job, AsyncMock())
    monkeypatch.setattr(jobs, "dispatch_orders", AsyncMock(side_effect=TypeError))

    asyncio.run(jobs.custom_poll_cycle(30))

    jobs.sync_purchases.assert_awaited_once_with(age=timedelta(seconds=30))
