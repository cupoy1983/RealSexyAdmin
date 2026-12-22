import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.model import FicOrderDetailModel, FicPurchaseOrderModel, FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order import jobs, preflight
from app.plugin.module_order import native_draft as draft
from app.plugin.module_order.model import OrderConfigModel
from app.plugin.module_order.recovery import OrderRecovery
from tests.module_order.test_procurement_validation import seed


@pytest.mark.parametrize("case", ["response", "fallback", "conflict", "interrupted", "manual", "multiple", "bad_qty", "vendor", "off", "lost", "not_sent"])
def test_native_draft(test_client, monkeypatch, case):
    monkeypatch.setattr(draft, "_supplier_cache", None)
    now = datetime(2026, 12, 15, 2)
    monkeypatch.setattr(draft, "utcnow", lambda: now)
    monkeypatch.setattr("app.plugin.module_order.recovery.utcnow", lambda: now)
    monkeypatch.setattr("app.plugin.module_order.recovery.purchase_gate", lambda *args: None)
    write = AsyncMock(return_value={"result": 1, "data": {"purchaseOrderCode": "DRAFT"} if case == "response" else {"status": 1}})
    monkeypatch.setattr(draft.kuaimai_cli, "_run", write)
    detail = AsyncMock()
    monkeypatch.setattr(draft.kuaimai_orders, "detail", detail)
    monkeypatch.setattr("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(side_effect=AssertionError("local only")))
    header = {"code": "DRAFT", "id": 123, "sourceId": "101", "sourceOrderId": "T",
              "status": "WAIT_VERIFY", "supplierCode": "0196"}
    empty = {"success": True, "total": 0, "list": []}
    found = {"success": True, "total": 1, "list": [header]}
    extra = dict(header, id=124, code="EXTRA")
    if case == "multiple":
        results = [{"success": True, "total": 2, "list": [header, extra]},
                   {"success": True, "total": 2, "list": [header, dict(extra, status="GOODS_CLOSED")]}]
    elif case in {"manual", "bad_qty"}:
        results = [found]
    elif case == "lost":
        results = [empty, found]
    else:
        results = [empty, empty]
    lookup = AsyncMock(side_effect=results)
    monkeypatch.setattr(draft.KuaimaiClient, "purchase_by_external_code", lookup)
    vendor = AsyncMock(return_value={"success": True, "total": 1, "list": [
        {"code": "196" if case == "vendor" else "0196", "name": "AI采购", "status": 1, "id": 22},
    ]})
    monkeypatch.setattr(draft.KuaimaiClient, "purchase_suppliers", vendor)
    monkeypatch.setattr(draft.KuaimaiClient, "purchase_by_code", AsyncMock(return_value={"success": True, "list": [{
        "code": "DRAFT", "id": 123, "sourceId": "101", "sourceOrderId": "T", "status": "WAIT_VERIFY", "supplierCode": "0196",
    }]}))
    monkeypatch.setattr(draft.KuaimaiClient, "purchase_details", AsyncMock(return_value={"success": True, "list": [{
        "purchaseOrderId": 123, "sysItemId": 880001, "sysSkuId": 880002, "count": 3 if case == "bad_qty" else 2,
    }]}))

    async def run():
        async with async_db_session() as db:
            row = await seed(db)
            row.sid = "101"
            config = await db.get(OrderConfigModel, 1)
            config.auto_purchase_enabled = True
            db.add_all([FicSyncCheckpointModel(task="refund", completed_through=now),
                        StoreModel(kuaimai_shop_id=row.shop_id, store_name="测试", platform="test", dropship_enabled=True,
                                   tags=[TagModel(tag_name="自营", business_type=BUSINESS_TYPE_SELF)])])
            lines = [dict(row.lines[0], num=1, id=i, oid=i+100, tid="T") for i in (11, 12)]
            if case in {"manual", "multiple", "bad_qty"}:
                lines = [dict(line, caigouCode="DRAFT") for line in lines]
            row.lines = lines
            raw = dict(sid=row.sid, userId=row.shop_id, warehouseId=7, tid="T", orders=lines,
                       sysStatus="WAIT_AUDIT", payTime=1796083200000, **row.source_flags, **row.address)
            detail.return_value = raw
            await sync_sales_order(db, raw, now)
            await db.flush()
            ready = await preflight.preflight_one(db, row.sid, now)
            assert ready, row.validation
            if case == "off":
                config.auto_purchase_enabled = False
                await db.flush()
            reserved = await draft.prepare(db, row.sid)
            if case == "bad_qty":
                assert reserved is None and row.state == "paused"
                assert not await OrderRecovery(db).active(row.sid)
                write.assert_not_called()
                return
            if case == "multiple":
                assert reserved is None and row.state == "paused"
                assert row.validation["code"] == "draft_lookup_retry"
                assert not row.notification and not await OrderRecovery(db).active(row.sid)
                row.checked_at -= timedelta(minutes=11)
                await db.flush()
                assert row.sid in await preflight.candidates(db, now)
                assert await preflight.preflight_one(db, row.sid, now)
                reserved = await draft.prepare(db, row.sid)
            if case in {"manual", "multiple"}:
                attempt_id, body = reserved
                attempt = await OrderRecovery(db).active(row.sid)
                assert body is None and attempt.id == attempt_id and attempt.state == "draft_ready"
                assert attempt.snapshot["check_trade_before_submit"]
                assert await draft.prepare(db, row.sid) is None
                vendor.assert_not_called()
                write.assert_not_called()
                return
            if case in {"vendor", "off"}:
                assert not reserved and not await OrderRecovery(db).active(row.sid)
                assert row.state == ("paused" if case == "vendor" else "pending")
                write.assert_not_called()
                return
            attempt_id, body = reserved
            if case == "not_sent":
                await draft.record_not_sent(db, row.sid, attempt_id, {"stage": "domain_unconfigured"})
                await db.flush()
                assert row.state == "paused" and not await OrderRecovery(db).active(row.sid)
                check = AsyncMock(side_effect=[False, True])
                monkeypatch.setattr(draft.kuaimai_cli, "order_domain_configured", check)
                row.checked_at = None
                await db.flush()
                assert not await preflight.preflight_one(db, row.sid, now)
                assert row.state == "paused" and not await OrderRecovery(db).active(row.sid)
                row.checked_at = None
                await db.flush()
                assert await preflight.preflight_one(db, row.sid, now)
                second, _ = await draft.prepare(db, row.sid)
                assert second != attempt_id
                write.assert_not_called()
                return
            assert await draft.prepare(db, row.sid) is None
            attempt = await OrderRecovery(db).active(row.sid)
            assert attempt.state == "draft_pending"
            assert (await draft.interrupted(db, now + timedelta(minutes=11)))[0].id == attempt_id
            detail.reset_mock()
            detail.return_value = {**raw, "orders": [dict(line, caigouCode="DRAFT") for line in lines]}
            if case == "interrupted":
                await draft.uncertain(db, row.sid, attempt_id)
                assert row.state == "paused" and attempt.active_sid == row.sid
                detail.return_value = raw
                with pytest.raises(CustomException):
                    await draft.confirm(db, row.sid, attempt_id, acknowledged=False)
                assert await draft.prepare(db, row.sid) is None
                assert (await draft.interrupted(db, now + timedelta(minutes=11)))[0].id == attempt_id
                write.assert_not_called()
                return
            code = await draft.send_once(body)
            write.assert_awaited_once()
            args = write.await_args.args[0]
            assert args[2] == draft.CREATE_PATH and write.await_args.kwargs["writing"]
            dto = json.loads(args[-1])["orderCaigouDtoList"]
            assert [d["orderId"] for d in dto] == [11, 12]
            assert all(d["supplierCode"] == "0196" and d["num"] == 1 for d in dto)
            if case == "conflict":
                detail.return_value["orders"][0]["caigouCode"] = "OTHER"
                with pytest.raises(CustomException):
                    await draft.confirm(db, row.sid, attempt_id, code, acknowledged=True)
                await draft.uncertain(db, row.sid, attempt_id)
                assert row.state == "paused" and attempt.state == "draft_unknown"
                return
            await draft.confirm(db, row.sid, attempt_id, code, acknowledged=case != "lost")
            if case == "lost":
                assert row.state == "reconciling" and attempt.state == "draft_ready"
                assert attempt.snapshot["check_trade_before_submit"]
                return
            assert detail.await_count == (0 if case == "response" else 1)
            assert attempt.state == "draft_ready" and attempt.platform_order_id is None
            assert (await db.get(FicPurchaseOrderModel, "km:123")).km_purchase_code == "DRAFT"
            assert list(await db.scalars(select(FicOrderDetailModel.km_purchase_code))) == ["DRAFT", "DRAFT"]
            assert await draft.prepare(db, row.sid) is None
            lookup.assert_awaited_once()
            await db.rollback()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["success", "timeout", "commit_failed", "reuse"])
def test_scheduler_commits_intent_before_single_write(monkeypatch, case):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    events = []

    @asynccontextmanager
    async def transaction():
        yield
        if case == "commit_failed" and events == ["reserved"]:
            raise RuntimeError("commit failed")
        if events == ["reserved"]:
            events.append("committed")

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(begin=transaction)

    async def prepare(db, sid):
        events.append("reserved")
        return "attempt", None if case == "reuse" else {"test": True}

    async def write(body):
        events.append("sent")
        if case == "timeout":
            raise TimeoutError()
        return "DRAFT"

    monkeypatch.setattr(jobs, "async_db_session", session)
    monkeypatch.setattr(jobs, "preflight_candidates", AsyncMock(return_value=["101"]))
    monkeypatch.setattr(jobs, "preflight_one", AsyncMock(return_value=True))
    dispatch = AsyncMock()
    monkeypatch.setattr(jobs, "dispatch_orders", dispatch)
    monkeypatch.setattr(draft, "prepare", prepare)
    monkeypatch.setattr(draft, "send_once", write)
    confirm = AsyncMock()
    monkeypatch.setattr(draft, "confirm", confirm)
    asyncio.run(jobs.preflight_orders())
    if case == "commit_failed":
        assert events == ["reserved"]
        confirm.assert_not_awaited()
        dispatch.assert_not_awaited()
    elif case == "reuse":
        assert events == ["reserved", "committed"]
        confirm.assert_not_awaited()
        dispatch.assert_awaited_once_with("101")
    else:
        assert events == ["reserved", "committed", "sent"]
        confirm.assert_awaited_once()
        assert confirm.await_args.args[1:] == ("101", "attempt", "DRAFT" if case == "success" else None)
        assert confirm.await_args.kwargs["acknowledged"] == (case == "success")
        dispatch.assert_awaited_once_with("101")
