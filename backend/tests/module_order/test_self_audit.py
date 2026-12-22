import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order import self_audit as audit
from app.plugin.module_product.archive.model import ItemSkuModel, ItemModel
from test_source_sync import seed, source


@pytest.fixture(autouse=True)
def directory(monkeypatch):
    monkeypatch.setattr(audit.kuaimai_orders, "templates", AsyncMock(return_value=[
        {"templateName": key, "templateId": "w" + key, "wlbTemplateType": 6} for key in ("10", "11")
    ]))


def rule(platform="pdd", channel_tag="", low=0, high=500, template="10"):
    return dict(platform=platform, channel_tag=channel_tag, min_g=low, max_g=high, template_name=template)


def policy(*rules):
    return audit.AuditSettings(enabled=True, start="00:00", end="23:59", delay_minutes=0, rules=list(rules))


def test_rules_and_channel_boundaries():
    with pytest.raises(ValidationError):
        policy(rule(), rule(low=499))
    with pytest.raises(ValidationError):
        policy(rule(template=" "))
    with pytest.raises(ValidationError):
        policy(rule(channel_tag="X"))
    raw = dict(source="1688", expressTemplateId=11, ifPlatformFx=True, tagList=[dict(name="X")])
    rules = policy(rule("cainiao"), rule("cainiao", "X"), rule("cainiao", "X", 500, 1000, "11"),
                   rule("cainiao", "Y", 0, 1000, "11")).rules
    assert audit.match_template(raw, 500, rules).template_name == "11"
    for changes in (dict(ifPlatformFx=None), dict(tagList=[]), dict(tagList=[dict(name="X"), dict(name="Y")]),
                    dict(ifPlatformFx=False)):
        with pytest.raises(CustomException):
            audit.match_template({**raw, **changes}, 500, rules)
    assert audit.match_template({**raw, "ifPlatformFx": False, "expressTemplateId": 10}, 499, rules).template_name == "10"


def test_cli_single_order_only(monkeypatch):
    call = AsyncMock(return_value={"result": 1, "data": {"status": "success"}})
    monkeypatch.setattr(audit.kuaimai_orders, "_run", call)
    with pytest.raises(CustomException):
        asyncio.run(audit.kuaimai_orders.audit_one("1,2"))
    assert asyncio.run(audit.kuaimai_orders.audit_one("123")) is True
    args = call.await_args.args[0]
    assert args[2] == "trade.audit.Y1650-84818"
    assert json.loads(args[-1]) == {"sid": "123", "sids": "123", "userSearch": "0", "containInsufficient": "false"}
    assert call.await_args.kwargs == {"writing": True}
    call.return_value = {"result": 1, "data": {"errorResult": [{"sid": "123"}]}}
    assert asyncio.run(audit.kuaimai_orders.audit_one("123")) is False


async def setup(db):
    now = audit.utcnow()
    await seed(db, "self")
    sku = await db.scalar(select(ItemSkuModel))
    sku.weight = Decimal("0.250")
    item = await db.scalar(select(ItemModel))
    item.weight = Decimal("0.700")
    raw = dict(source("123"), source="pdd", expressTemplateId=11, stockStatus="NORMAL", weight="0.5", warehouseId=7, wlbTemplateType=6)
    raw["orders"][0].update(num=2, stockStatus="NORMAL", sysStatus="WAIT_AUDIT")
    cfg = await audit.OrderService(db).config()
    cfg.payment_start = now - timedelta(days=1)
    cfg.auto_purchase_enabled = False
    cfg.audit_config = None
    row = audit.SourceOrderModel(sid="123", shop_id=raw["userId"], paid_at=now, source_status="WAIT_AUDIT",
                                 state="self_fulfilled", reason="自发", lines=raw["orders"], address={}, synced_at=now)
    raw["payTime"] = int((now - timedelta(hours=1)).replace(tzinfo=UTC).timestamp() * 1000)
    db.add_all([row, audit.FicSyncCheckpointModel(task="refund", completed_through=now),
                StoreModel(kuaimai_shop_id=row.shop_id, store_name="测试", platform="test", dropship_enabled=False, audit_enabled=True,
                           tags=[TagModel(tag_name="测试", business_type=BUSINESS_TYPE_SELF)])])
    await sync_sales_order(db, raw, now)
    await db.flush()
    assert not await audit.candidates(db)
    await audit.save_settings(db, policy(rule(), rule(low=500, high=1000, template="11")))
    assert cfg.auto_purchase_enabled is False
    assert await audit.candidates(db) == [row.sid]
    return row, raw, cfg


def test_eligibility_and_notice(test_client, monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(audit, "send_group", send)

    async def run():
        async with async_db_session() as db:
            row, raw, cfg = await setup(db)
            for changes in (dict(isRefund=1), dict(isHalt=1), dict(isCancel=1), dict(stockStatus="INSUFFICIENT"),
                            dict(buyerMessage="留言"), dict(needMerge=True), dict(sysStatus="FINISHED_AUDIT"),
                            dict(userId="other"), dict(outSid="x"), dict(source="sys")):
                assert not await audit.reserve(db, row.sid, {**raw, **changes})
                assert row.audit_result["state"] == "blocked"
                await db.flush()
            await db.flush()
            await audit.notify_audits(db, None)
            await db.flush()
            await audit.notify_audits(db, None)
            send.assert_awaited_once()
            assert await audit.reserve(db, row.sid, raw), row.audit_result
            assert Decimal(row.audit_result["grams"]) == 500
            await db.flush()
            assert not await audit.reserve(db, row.sid, raw)
            assert row.audit_result["state"] == "unknown"
            audit.reconcile(row, {**raw, "sysStatus": "WAIT_EXPRESS_PRINT", "expressTemplateId": 12})
            assert row.audit_result["state"] == "changed"
            await db.flush()
            assert not await audit.candidates(db)
            await db.rollback()

    asyncio.run(run())


def test_timeout_recovers_by_read_only(test_client, monkeypatch):
    async def run():
        async with async_db_session() as db:
            row, raw, _ = await setup(db)
            monkeypatch.setattr(audit, "async_db_session", lambda: nullcontext(db))
            monkeypatch.setattr(db, "begin", db.begin_nested)
            detail = AsyncMock(side_effect=[raw, raw, {**raw, "sysStatus": "FINISHED_AUDIT"}])
            send = AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(audit.kuaimai_orders, "detail", detail)
            monkeypatch.setattr(audit.kuaimai_orders, "audit_one", send)
            await audit.run_batch()
            assert row.audit_result["state"] == "unknown", row.audit_result
            await audit.run_batch()
            assert row.audit_result["state"] == "confirmed"
            await audit.run_batch()
            send.assert_awaited_once_with("123")
            assert detail.await_count == 3
            await db.rollback()

    asyncio.run(run())


def test_audit_permission_and_independent_settings(test_client, monkeypatch):
    from app.config.setting import settings
    from app.core.base_schema import AuthSchema, CoreUserSchema
    from app.core.dependencies import get_current_user

    monkeypatch.setattr(settings, "OPERATION_RECORD_METHOD", [])
    url = "/order/audit-settings"
    assert test_client.get(url).status_code == 401
    overrides = test_client.app.dependency_overrides
    monkeypatch.setitem(overrides, get_current_user, lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=False)))
    assert test_client.put(url, json={"enabled": False}).status_code == 403
    overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=True))
    before = test_client.get("/order/config").json()["data"]
    current = test_client.get(url).json()["data"]["settings"]
    try:
        assert test_client.put(url, json={"enabled": False, "rules": [rule()]}).json()["success"]
        assert test_client.get(url).json()["data"]["settings"]["rules"] == [rule()]
        assert test_client.get("/order/config").json()["data"] == before
    finally:
        test_client.put(url, json=current)


def test_regular_poll_runs_audit_after_refunds(monkeypatch):
    from unittest.mock import MagicMock
    from app.plugin.module_order import jobs

    redis = MagicMock()
    redis.__aenter__.return_value = redis
    redis.exists = AsyncMock(return_value=False)
    monkeypatch.setattr(jobs.Redis, "from_url", lambda *_: redis)
    events = []
    monkeypatch.setattr(jobs, "sync_sales_refunds", AsyncMock(side_effect=lambda: events.append("refund")))
    monkeypatch.setattr(jobs, "audit_orders", AsyncMock(side_effect=lambda: events.append("audit")))
    asyncio.run(jobs.regular_poll("order_refund_sync"))
    assert events == ["refund", "audit"]
    redis.exists.return_value = True
    asyncio.run(jobs.regular_poll("order_refund_sync"))
    assert events == ["refund", "audit"]


def test_default_off_missing_weight_and_sku_stock(test_client):
    async def run():
        async with async_db_session() as db:
            row, raw, cfg = await setup(db)
            await audit.save_settings(db, audit.AuditSettings())
            assert not await audit.reserve(db, row.sid, raw)
            assert not await audit.candidates(db)
            await audit.save_settings(db, policy(rule(high=2000, template="11")))
            bad_line = {**raw["orders"][0], "stockStatus": "INSUFFICIENT"}
            assert not await audit.reserve(db, row.sid, {**raw, "orders": [bad_line]})
            sku = await db.scalar(select(ItemSkuModel))
            item = await db.scalar(select(ItemModel))
            sku.weight = item.weight = None
            raw["weight"] = "0"
            await db.flush()
            assert not await audit.reserve(db, row.sid, raw)
            assert "重量" in row.audit_result["reason"]
            raw["weight"] = "1.400"
            await db.flush()
            assert await audit.reserve(db, row.sid, raw)
            assert Decimal(row.audit_result["grams"]) == 1400
            await db.rollback()

    asyncio.run(run())


def test_notice_and_approval(test_client, monkeypatch):
    async def run():
        async with async_db_session() as db:
            row, raw, cfg = await setup(db)
            shop = await db.scalar(select(StoreModel).where(StoreModel.kuaimai_shop_id == row.shop_id))
            shop.audit_enabled = False
            await db.flush()
            assert not await audit.candidates(db)
            assert not await audit.reserve(db, row.sid, raw)
            shop.audit_enabled = True
            cfg.audit_config = {**cfg.audit_config, "delay_minutes": 60}
            await db.flush()
            assert not await audit.candidates(db)
            cfg.audit_config = {**cfg.audit_config, "delay_minutes": 0, "keywords": ["改址"]}
            await db.flush()
            raw["buyerMessage"] = "确认"
            assert not await audit.reserve(db, row.sid, raw)
            await db.flush()
            assert "已确认" in await audit.confirm_message(db, row.sid, 1, audit.utcnow())
            await db.flush()
            for fields, reason in [({"sellerMemo": "需改址"}, "关键词"), ({"stockStatus": "INSUFFICIENT"}, "人工采购"),
                                   ({"isRefund": 1}, "售后"), ({"buyerMessage": "修改"}, "留言")]:
                assert not await audit.reserve(db, row.sid, {**raw, **fields})
                assert reason in row.audit_result["reason"]
                await db.flush()
            raw["buyerMessage"] = "修改"
            await audit.confirm_message(db, row.sid, 1, audit.utcnow())
            await db.flush()
            assert await audit.reserve(db, row.sid, raw) is True
            await db.rollback()
    asyncio.run(run())


@pytest.mark.parametrize("submit_audit", [True, False])
def test_template_switch_recheck(test_client, monkeypatch, submit_audit):
    async def run():
        async with async_db_session() as db:
            row, raw, cfg = await setup(db)
            cfg.audit_config = {**cfg.audit_config, "submit_audit": submit_audit}
            monkeypatch.setattr(audit, "async_db_session", lambda: nullcontext(db))
            monkeypatch.setattr(db, "begin", db.begin_nested)
            old = {**raw, "expressTemplateId": 10}
            change, submit = AsyncMock(), AsyncMock(return_value=True)
            monkeypatch.setattr(audit.kuaimai_orders, "assign_template", change)
            monkeypatch.setattr(audit.kuaimai_orders, "audit_one", submit)
            monkeypatch.setattr(audit.kuaimai_orders, "detail", AsyncMock(side_effect=[
                old, old, old, raw, {**raw, "sysStatus": "FINISHED_AUDIT"}]))
            await audit.run_batch()
            await audit.run_batch()
            submit.assert_not_awaited()
            await audit.run_batch()
            change.assert_awaited_once_with("123", "7", "11")
            if not submit_audit:
                assert row.audit_result["state"] == "template_ready"
                assert not await audit.candidates(db)
                submit.assert_not_awaited()
                send = AsyncMock()
                monkeypatch.setattr(audit, "send_group", send)
                await audit.notify_audits(db, None)
                send.assert_not_awaited()
                cfg.audit_config = {**cfg.audit_config, "submit_audit": True}
                await db.flush()
                audit.kuaimai_orders.detail.side_effect = [raw, {**raw, "sysStatus": "FINISHED_AUDIT"}]
                await audit.run_batch()
                change.assert_awaited_once()
            submit.assert_awaited_once_with("123")
            assert row.audit_result["state"] == "confirmed"
            await db.rollback()
    asyncio.run(run())


def test_template_transport_and_duplicate(monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(audit.kuaimai_orders, "_run", call)
    asyncio.run(audit.kuaimai_orders.assign_template("123", "7", "11"))
    body = json.loads(call.await_args.args[0][-1])
    assert body["sid"] == "123" and body["needGetWaybill"] == "0" and body["templateId"] == "11"
    with pytest.raises(CustomException):
        asyncio.run(audit.kuaimai_orders.assign_template("1,2", "7", "11"))
    audit.kuaimai_orders.templates.return_value *= 2
    with pytest.raises(CustomException):
        asyncio.run(audit.resolve_template("7", policy(rule()).rules[0]))
