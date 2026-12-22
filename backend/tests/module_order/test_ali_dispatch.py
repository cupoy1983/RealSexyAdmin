from decimal import Decimal
import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.model import FicOrderDetailModel, FicOrderModel, FicPurchaseOrderModel, FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order import ali_dispatch as dispatch
from app.plugin.module_order import jobs, reconciliation
from app.plugin.module_order.model import OrderConfigModel, PurchaseAttemptModel
from app.plugin.module_order.recovery import OrderRecovery
from tests.module_order.test_procurement_validation import seed
from tests.module_order.test_reconciliation import detail

NOW = datetime(2026, 12, 15, 2)
KM_ID = str(2**53 + 7)
ALI_ID = str(2**63 + 11)
SNAPSHOT = {"km_purchase_id": KM_ID, "km_purchase_code": "DRAFT"}


async def scenario(db):
    row = await seed(db)
    row.sid = "101"
    row.address = {**row.address, "receiverMobile": "fixture-1"}
    row.lines = [dict(row.lines[0], id=11, tid="T", caigouCode="DRAFT")]
    row.state, row.reason = "reconciling", "关联草稿"
    config = await db.get(OrderConfigModel, 1)
    config.auto_purchase_enabled, config.supplier_message = True, "统一说明"
    db.add_all([FicSyncCheckpointModel(task="refund", completed_through=NOW),
                StoreModel(kuaimai_shop_id=row.shop_id, store_name="测试", platform="test", dropship_enabled=True,
                           tags=[TagModel(tag_name="自营", business_type=BUSINESS_TYPE_SELF)])])
    raw = dict(sid=row.sid, userId=row.shop_id, warehouseId=7, tid="T", orders=deepcopy(row.lines),
               sysStatus="WAIT_AUDIT", payTime=1796083200000, sellerMemo="内部备注【代发】外部内容", buyerMessage="买家留言",
               **row.source_flags, **row.address)
    await sync_sales_order(db, raw, NOW)
    await db.flush()
    order = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == row.sid))
    line = await db.scalar(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == order.id))
    assert line.km_purchase_code == "DRAFT"
    purchase = FicPurchaseOrderModel(order_id=order.id, key="km:" + KM_ID, km_purchase_id=KM_ID, km_purchase_code="DRAFT",
                                     method="system", erp_status="WAIT_VERIFY", synced_at=NOW)
    attempt = PurchaseAttemptModel(id="test-ali", sid=row.sid, active_sid=row.sid, out_order_id=row.sid,
                                   state="draft_ready", method="system", created_at=NOW, updated_at=NOW,
                                   snapshot={**SNAPSHOT, "address": row.address, "validation": {
                                       "draft_identity": [["11", "880001", "880002", "PROC-FIXTURE-01", "2"]],
                                       "lines": [{"line_id": "11", "quantity": "2", "offer_id": "990001", "spec_id": "SPEC-A"}],
                                   }})
    db.add_all([purchase, attempt])
    await db.flush()
    return row, raw, purchase, attempt


@pytest.mark.parametrize("case", ["remapped", "wrong_qty", "normal", "timeout", "missing", "linked", "different_external", "conflicting_trade", "wrong_address", "wrong_buyer", "price",
                                  "off", "manual", "refund", "expired", "no_phone", "split", "crash", "masked", "missing_amount", "login_missing", "old_trade", "external_missing",
                                  "competing", "disabled_during_check", "resume", "pipeline", "reuse_existing", "reuse_empty"])
def test_dispatch_workflow(test_client, monkeypatch, case):
    monkeypatch.setattr(dispatch, "_buyer_cache", None)
    monkeypatch.setattr(jobs.native_draft, "_supplier_cache", None)
    clock = [NOW]
    monkeypatch.setattr(dispatch, "utcnow", lambda: clock[0])
    monkeypatch.setattr(reconciliation, "utcnow", lambda: NOW)
    from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

    header = {"code": "DRAFT", "id": KM_ID, "sourceId": "101", "sourceOrderId": "T",
              "supplierCode": "0196", "status": "WAIT_VERIFY"}
    for method in ("purchase_by_code", "purchase_by_external_code"):
        monkeypatch.setattr(KuaimaiClient, method, AsyncMock(return_value={"success": True, "total": 1, "list": [header]}))
    if case == "pipeline":
        KuaimaiClient.purchase_by_external_code.return_value = {"success": True, "total": 0, "list": []}
    monkeypatch.setattr(KuaimaiClient, "purchase_details", AsyncMock(return_value={"success": True, "list": [{
        "purchaseOrderId": KM_ID, "sysItemId": 880001, "sysSkuId": 880002, "count": 2,
    }]}))
    monkeypatch.setattr("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(side_effect=AssertionError("local only")))
    buyer = detail()
    buyer["result"]["baseInfo"].update(idOfStr=ALI_ID, totalAmount=22 if case == "price" else 21, shippingFee=1,
                                       createTime=NOW.strftime("%Y%m%d%H%M%S000+0000"), outOrderId="T", buyerLoginId="other" if case == "wrong_buyer" else "FIXTURE")
    if case in {"remapped", "wrong_qty"}:
        buyer["result"]["productItems"][0].update(productID="990002", specId="SPEC-B", quantity=3 if case == "wrong_qty" else 2)
    if case == "different_external":
        buyer["result"]["baseInfo"]["outOrderId"] = "KM-GENERATED"
    buyer["result"]["nativeLogistics"]["mobile"] = "different" if case == "wrong_address" else "fixture-1"
    monkeypatch.setattr(reconciliation.ali1688_orders, "detail", AsyncMock(return_value=buyer))
    async def lookup(start, end, number):
        assert number == "T"
        if case == "reuse_existing":
            return ALI_ID
        if case == "split":
            raise CustomException(msg="1688 外部采购编号未返回唯一交易，需人工核对")
        if case in {"missing", "crash"} or not polls:
            polls.append(1)
            return None
        polls.append(1)
        return ALI_ID
    search = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(reconciliation.ali1688_orders, "order_by_external_id", search)
    if case == "login_missing":
        buyer["result"]["baseInfo"].pop("buyerLoginId")
    if case == "external_missing":
        buyer["result"]["baseInfo"].pop("outOrderId")
    if case == "old_trade":
        buyer["result"]["baseInfo"]["createTime"] = (NOW - timedelta(hours=1)).strftime("%Y%m%d%H%M%S000+0000")
    if case == "missing_amount":
        buyer["result"]["baseInfo"].pop("shippingFee", None)
    submitted, polls, drafts = [], [], []

    async def cli(args, *, writing):
        api = args[2]
        data = json.loads(args[-1])
        if api == dispatch.ACCOUNT:
            assert not writing
            return {"result": 1, "data": {"code": "success", "data": {"total": 1, "records": [{
                "enableStatus": 1, "status": 1, "platform": "1688", "id": 55, "accountName": "FIXTURE",
                "lastAuthTime": 1 if case == "expired" else 2_000_000_000_000,
            }]}}}
        assert writing
        if api == jobs.native_draft.CREATE_PATH:
            drafts.append(data)
            return {"result": 1, "data": {"purchaseOrderCode": "DRAFT"}}
        if api == dispatch.CREATE:
            submitted.append(data)
            if case == "timeout":
                raise CustomException(msg="超时")
            return {"result": 1, "data": {"result": "success"}}
        pytest.fail("禁止进度查询或额外调用")

    monkeypatch.setattr(dispatch.kuaimai_cli, "_run", cli)

    async def run():
        async with async_db_session() as db:
            row, raw, purchase, attempt = await scenario(db)
            monkeypatch.setattr(dispatch.kuaimai_orders, "detail", AsyncMock(return_value=raw))
            if case == "masked":
                raw["receiverMobile"] = "fixt***1"
                attempt.snapshot = {**attempt.snapshot, "address": {**row.address, "receiverMobile": raw["receiverMobile"]}}
            if case == "manual":
                purchase.method = "manual"
            elif case == "refund":
                raw["isRefund"] = 1
            elif case == "no_phone":
                raw["receiverMobile"] = ""
            if case in {"reuse_existing", "reuse_empty"}:
                attempt.snapshot = {**attempt.snapshot, "check_trade_before_submit": True}
            await db.flush()

            @asynccontextmanager
            async def session():
                from types import SimpleNamespace
                yield SimpleNamespace(begin=db.begin_nested, get=db.get, scalar=db.scalar, scalars=db.scalars,
                                      add=db.add, flush=db.flush, begin_nested=db.begin_nested, execute=db.execute)

            monkeypatch.setattr(jobs, "async_db_session", session)
            if case == "resume":
                row.state = "paused"
                await db.flush()
                await OrderRecovery(db).retry(row.sid, 7)
                assert row.state == "reconciling" and not drafts
            if case == "pipeline":
                await db.delete(purchase)
                await db.delete(attempt)
                raw["orders"][0]["caigouCode"] = None
                row.state, row.checked_at = "paused", None
                await sync_sales_order(db, raw, NOW)
                await db.flush()
                await OrderRecovery(db).retry(row.sid, 7)
                monkeypatch.setattr(jobs.native_draft, "utcnow", lambda: NOW)
                monkeypatch.setattr("app.plugin.module_order.recovery.purchase_gate", lambda *_: None)
                monkeypatch.setattr(KuaimaiClient, "purchase_suppliers", AsyncMock(return_value={
                    "success": True, "total": 1, "list": [{"code": "0196", "name": "AI采购", "status": 1, "id": 22}],
                }))
                assert await jobs.preflight_one(db, row.sid, NOW), row.reason
                attempt_id, payload = await jobs.native_draft.prepare(db, row.sid)
                code = await jobs.native_draft.send_once(payload)
                raw["orders"][0]["caigouCode"] = code
                await jobs.native_draft.confirm(db, row.sid, attempt_id, code, acknowledged=True)
                attempt = await OrderRecovery(db).active(row.sid)
                purchase = await db.get(FicPurchaseOrderModel, "km:" + KM_ID)
                assert attempt.state == "draft_ready" and len(drafts) == 1
                await db.flush()
            if case in {"competing", "disabled_during_check"}:
                validate = dispatch._validate

                async def concurrent_change(*args):
                    result = await validate(*args)
                    if case == "competing":
                        from app.plugin.module_order.model import SourceOrderModel
                        db.add(SourceOrderModel(sid="102", shop_id=row.shop_id, source_status="WAIT_AUDIT",
                                                state="reconciling", reason="提交中", address={}, lines=[], synced_at=NOW))
                        await db.flush()
                        db.add(PurchaseAttemptModel(id="other", sid="102", active_sid="102", out_order_id="102",
                                                    method="system", state="ali_pending", snapshot={},
                                                    created_at=NOW, updated_at=NOW))
                    else:
                        config = await db.get(OrderConfigModel, 1)
                        config.auto_purchase_enabled = False
                    await db.flush()
                    return result

                monkeypatch.setattr(dispatch, "_validate", concurrent_change)
                await jobs.dispatch_orders()
                assert not submitted and attempt.state == "draft_ready"
                return
            if case == "crash":
                assert await dispatch.reserve(db, "101")
                attempt.updated_at = NOW - timedelta(minutes=5)
                await db.flush()
            if case == "off":
                config = await db.get(OrderConfigModel, 1)
                config.auto_purchase_enabled = False
                await db.flush()
            await jobs.dispatch_orders()
            if case == "reuse_existing":
                assert not submitted and not drafts
                assert attempt.platform_order_id == ALI_ID and row.state == "purchased", row.reason
                return
            if case == "reuse_empty":
                assert search.await_count == 1 and len(submitted) == 1 and not drafts
                assert attempt.state == "ali_pending"
                return
            if case in {"off", "manual", "refund", "expired", "no_phone"}:
                assert not submitted and not polls
                assert row.state == ("reconciling" if case == "off" else "paused")
                return
            if case == "crash":
                assert not submitted and attempt.state == "intent" and row.state == "paused"
                return
            assert attempt.state == "ali_pending" and not attempt.platform_order_id, row.reason
            assert len(submitted) == 1
            body = submitted[0]
            assert body["orderMode"] == 1 and body["orderIds"] == KM_ID and body["purchaseUserId"] == 55
            assert "receiveAddressId" not in body and "outOrderId" not in body
            assert body["purchaseOrderRequestVOList"] == [{
                "purchaseOrderId": int(KM_ID), "platformOrderMessage": "买家留言\n外部内容\n统一说明",
            }]
            config = await db.get(OrderConfigModel, 1)
            config.auto_purchase_enabled = False
            await db.flush()
            await jobs.dispatch_orders()
            assert attempt.state == ("intent" if case == "split" else "ali_pending") and attempt.platform_order_id is None
            clock[0] += timedelta(seconds=16)
            if case == "conflicting_trade":
                purchase.buyer_order_no = "991234"
                await db.flush()
            if case == "linked":
                purchase.buyer_order_no = ALI_ID
            if case in {"missing", "linked"}:
                attempt.updated_at = NOW - timedelta(minutes=5)
                await db.flush()
            await jobs.dispatch_orders()
            await jobs.dispatch_orders()
            assert len(submitted) == 1 and search.await_count <= 2
            await db.refresh(purchase)
            assert attempt.active_sid == "101"
            if case in {"remapped", "normal", "timeout", "resume", "pipeline", "linked", "price", "masked", "missing_amount"}:
                assert row.state == "purchased", row.reason
                assert attempt.platform_order_id == purchase.buyer_order_no == ALI_ID
                assert purchase.trade_status == "waitbuyerpay"
                assert Decimal(attempt.snapshot["cost_total"]) == 20
                if case == "remapped":
                    from app.plugin.module_order import notification as notice
                    from types import SimpleNamespace
                    assert attempt.snapshot["validation"]["lines"][0]["spec_id"] == "SPEC-A"
                    assert attempt.snapshot["trade_lines"][0]["spec_id"] == "SPEC-B"
                    monkeypatch.setattr(notice, "notice_settings", lambda: SimpleNamespace(ORDER_DINGTALK_NOTIFY_ENABLED=True))
                    monkeypatch.setattr(notice, "route", lambda: SimpleNamespace(business="test"))
                    send = AsyncMock(side_effect=[TimeoutError(), None])
                    monkeypatch.setattr(notice, "send_group", send)
                    with pytest.raises(TimeoutError):
                        await notice.notify_mapping_changes(db, None)
                    assert attempt.snapshot["mapping_notice"] == "pending"
                    await notice.notify_mapping_changes(db, None)
                    await notice.notify_mapping_changes(db, None)
                    assert send.await_count == 2 and attempt.snapshot["mapping_notice"] == "sent"
                if case in {"price", "missing_amount"}:
                    assert "暂停付款" in purchase.aftersales_issue
                    assert purchase.aftersales_notice == purchase.aftersales_issue
                else:
                    assert not purchase.aftersales_issue
                assert search.await_count == 2
                if case == "pipeline":
                    assert KuaimaiClient.purchase_details.await_count == 1
                    assert KuaimaiClient.purchase_by_code.await_count == 1
                    assert KuaimaiClient.purchase_by_external_code.await_count == 1
                    assert dispatch.kuaimai_orders.detail.await_count == 4
            elif case == "conflicting_trade":
                assert row.state == "paused" and not attempt.platform_order_id
                assert purchase.buyer_order_no == "991234" and attempt.snapshot["ali_receipt"] == ALI_ID
                assert search.await_count == 2
            else:
                assert row.state == "paused" and not attempt.platform_order_id and not purchase.buyer_order_no
                history = await OrderRecovery(db).history(row.sid)
                if case in {"wrong_buyer", "wrong_address"}:
                    assert history["attempts"][0]["pending_receipt"] == ALI_ID
            await db.rollback()

    asyncio.run(run())


def test_cached_buyer_and_supplier_expire(monkeypatch):
    from types import SimpleNamespace

    draft = jobs.native_draft
    monkeypatch.setattr(draft, "_supplier_cache", None)
    monkeypatch.setattr(dispatch, "_buyer_cache", None)
    clock = [NOW]
    monkeypatch.setattr(draft, "utcnow", lambda: clock[0])
    vendor = AsyncMock(return_value={"success": True, "total": 1, "list": [
        {"id": 22, "code": "0196", "name": "AI采购", "status": 1},
    ]})
    account = AsyncMock(return_value={"code": "success", "data": {"total": 1, "records": [{
        "platform": "1688", "id": 55, "status": 1, "enableStatus": 1, "accountName": "fixture",
        "lastAuthTime": 2_000_000_000_000,
    }]}})
    monkeypatch.setattr(dispatch, "_call", account)

    async def run():
        client = SimpleNamespace(purchase_suppliers=vendor)
        for _ in range(2):
            assert (await draft.supplier(client))["supplierCode"] == "0196"
            assert await dispatch.buyer(clock[0]) == (55, "fixture")
        assert account.await_count == vendor.await_count == 1
        clock[0] += timedelta(minutes=5)
        await dispatch.buyer(clock[0])
        await draft.supplier(client)
        assert account.await_count == 2 and vendor.await_count == 1
        clock[0] += timedelta(days=1)
        await draft.supplier(client)
        assert vendor.await_count == 2
        account.return_value["data"]["records"][0]["accountName"] = ""
        with pytest.raises(CustomException):
            await dispatch.buyer(clock[0])

    asyncio.run(run())


def test_changed_mapping_does_not_guess_equal_quantity_lines():
    original = {("A", "1"): 1, ("A", "2"): 1}
    actual = {("B", "3"): 1, ("B", "4"): 1}
    lines = [{"offer_id": o, "spec_id": s} for o, s in original]
    assert reconciliation.resolved_trade_lines(lines, original, actual) == []
