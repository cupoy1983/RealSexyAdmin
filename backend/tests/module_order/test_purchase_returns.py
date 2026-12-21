import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.fic_order.controller import Resolution, resolve_issue
from app.plugin.module_ecommerce.fic_order.model import (
    FicOrderDetailModel,
    FicOrderModel,
    FicPurchaseRefundModel,
    FicRefundDetailModel,
    FicRefundModel,
)
from app.plugin.module_ecommerce.fic_order.purchase_sync import payment_breakdown, sync_buyer_refunds
from app.plugin.module_order import purchase_returns as returns
from app.plugin.module_order.recovery import OrderRecovery
from app.plugin.module_order.refund_plan import refund_scope
from app.plugin.module_order.repurchase import refund_block
from tests.module_order.test_ali_dispatch import ALI_ID, KM_ID, NOW, scenario


@pytest.mark.parametrize("mode", ["ok", "errors", "timeout", "already", "unsupported", "partial", "crash", "after_withdrawal"])
def test_close_workorder_after_both_refunds(test_client, monkeypatch, mode):
    async def run():
        async with async_db_session() as db:
            source, _, purchase, attempt = await scenario(db)
            sale = await db.get(FicOrderModel, purchase.order_id)
            sale.erp_status, sale.refund_status, sale.paid_amount = "CLOSED", "HAS_REFUNDED", Decimal("25")
            source.state = attempt.state = "purchased"
            attempt.platform_order_id = purchase.buyer_order_no = ALI_ID
            purchase.trade_status, purchase.payable_amount, purchase.payable_shipping = "cancel", 14, 3
            ticket = FicRefundModel(source_id="ticket", order_id=sale.id, source_sid=sale.sid, shop_id=sale.shop_id,
                                    aftersale_type="1", workorder_status="2",
                                    platform_refund_amount=20 if mode == "partial" else 25,
                                    source_updated_at=NOW, synced_at=NOW)
            refund = FicPurchaseRefundModel(refund_no="TQ33", purchase_key=purchase.key, entry_ids=[KM_ID],
                                            platform_status="refundsuccess", applied_amount=11, applied_shipping=3,
                                            refunded_amount=11, refunded_shipping=3, synced_at=NOW)
            purchase.aftersales = {"cases": {"ticket": {"entries": [KM_ID], "refund_no": "TQ33", "full": True,
                                                       "payment": 1100, "carriage": 300, "shipping": 300}}}
            db.add_all([ticket, refund])
            if mode == "after_withdrawal":
                db.add_all([
                    FicRefundModel(source_id="old-ticket", order_id=sale.id, source_sid=sale.sid, shop_id=sale.shop_id,
                                   aftersale_type="1", workorder_status="10", platform_refund_id="old-platform-refund",
                                   platform_refund_amount=25, source_updated_at=NOW, synced_at=NOW),
                    FicPurchaseRefundModel(refund_no="TQ21", purchase_key=purchase.key, entry_ids=[KM_ID],
                                           platform_status="refundclose", applied_amount=11, applied_shipping=3,
                                           synced_at=NOW),
                ])
                cases = purchase.aftersales["cases"]
                purchase.aftersales = {"cases": {**cases, "old-ticket": {
                    **cases["ticket"], "refund_no": "TQ21", "status": "refundclose",
                }}}
            await db.flush()

            @asynccontextmanager
            async def session():
                yield SimpleNamespace(begin=db.begin_nested, get=db.get, scalar=db.scalar,
                                      scalars=db.scalars, execute=db.execute, flush=db.flush, get_bind=db.get_bind)

            monkeypatch.setattr(returns, "async_db_session", session)
            monkeypatch.setenv("ORDER_DROPSHIP_REFUND_ENABLED", "1")
            remote_status = {"already": 9, "unsupported": 10}.get(mode, 2)
            lookup = AsyncMock(return_value={"success": True, "list": [
                {"id": "ticket", "sid": sale.sid, "status": remote_status, "afterSaleType": 1},
            ]})
            submit = AsyncMock(
                return_value={"success": True, "errors": [{"errorMsg": "拒绝"}] if mode == "errors" else []},
                side_effect=TimeoutError if mode == "timeout" else None,
            )
            monkeypatch.setattr(returns.KuaimaiClient, "list_aftersales", lookup)
            monkeypatch.setattr(returns.KuaimaiClient, "_call", submit)
            create_refund = AsyncMock(side_effect=AssertionError)
            monkeypatch.setattr(returns.ali1688_orders, "create_refund", create_refund)
            if mode == "crash":
                work = await returns.reserve(db, sale.id, NOW, close_workorder=True)
                assert isinstance(work, returns.WorkorderClosure)
                purchase.synced_at = NOW + returns.timedelta(minutes=10)
                await returns.process(sale.id, purchase.synced_at)
            else:
                await returns.process(sale.id, NOW)
            if mode in {"errors", "timeout", "unsupported", "crash"}:
                assert "请在快麦人工核实" in purchase.aftersales_issue
                assert purchase.aftersales_notice == purchase.aftersales_issue
                purchase.aftersales_notice = None
            await returns.process(sale.id, purchase.synced_at)
            assert lookup.await_count == int(mode not in {"partial", "crash"})
            assert submit.await_count == int(mode in {"ok", "errors", "timeout", "after_withdrawal"})
            assert ticket.workorder_status == "2"
            assert purchase.aftersales_notice != returns.WORKORDER_FAILED.format(ticket_id="ticket")
            create_refund.assert_not_awaited()
            await db.rollback()

    asyncio.run(run())


def test_next_purchase_batch_and_no_resubmit(test_client, monkeypatch):
    from app.plugin.module_order import jobs

    batches = AsyncMock(side_effect=[list(range(20)), [20], []])
    sync = AsyncMock()
    after = AsyncMock()
    monkeypatch.setattr(jobs, "due_purchase_orders", batches)
    monkeypatch.setattr(jobs, "pending_intents", AsyncMock(return_value=[]))
    monkeypatch.setattr(jobs.native_draft, "interrupted", AsyncMock(return_value=[]))
    monkeypatch.setattr(jobs, "sync_purchases_for_order", sync)
    monkeypatch.setattr(jobs.purchase_returns, "process", after)
    monkeypatch.delenv("ORDER_DROPSHIP_CANCEL_ENABLED", raising=False)
    asyncio.run(jobs.sync_purchases())
    assert [call.args[1] for call in sync.await_args_list] == list(range(21))
    assert [call.args[0] for call in after.await_args_list] == list(range(21))


def test_refund_response_requires_confirmed_identifier(monkeypatch):
    api = returns.ali1688_orders
    calls = []

    def request(name, body):
        calls.append(name)
        return {"result": {"success": True, "result": {"refundId": body["reply"]}}}

    monkeypatch.setattr(api, "_request", request)
    assert asyncio.run(api.create_refund({"reply": "TQ22"})) == "TQ22"
    with pytest.raises(CustomException):
        asyncio.run(api.create_refund({"reply": ""}))
    assert calls == [api.CREATE_REFUND, api.CREATE_REFUND]


def detail():
    return {"success": True, "result": {
        "baseInfo": {"idOfStr": ALI_ID, "refund": 0, "sellerOrder": False, "buyerLoginId": "buyer", "status": "waitsellersend",
                     "payTime": "20261215090000" "000+0800", "shippingFee": "2", "totalAmount": "55"},
        "tradeTerms": [{"payStatus": 2, "phasAmount": "13.25"}],
        "productItems": [{"productID": "990001", "specId": "SPEC-A", "quantity": 2,
                          "subItemIDString": KM_ID, "itemAmount": "11.25"}],
    }}


def test_exact_entries_without_shipping():
    sale = SimpleNamespace(paid_amount=20)
    lines = [SimpleNamespace(id=x, paid_amount=10, quantity=2, source_detail_id=str(x)) for x in (1, 2)]
    ticket = SimpleNamespace(aftersale_type="1", goods_status="1", platform_refund_amount=10)
    items = [SimpleNamespace(order_detail_id=1, requested_quantity=2, platform_refund_amount=10)]
    mappings = [{"line_id": str(x), "quantity": "2", "offer_id": "990001", "spec_id": f"SPEC-{s}"}
                for x, s in [(1, "A"), (2, "B")]]
    snapshot = {"validation": {"lines": mappings}}
    trade = detail()["result"]
    trade["baseInfo"]["status"] = "waitbuyerreceive"
    trade["productItems"].append(dict(trade["productItems"][0], specId="SPEC-B", subItemIDString="33"))
    trade["tradeTerms"][0]["phasAmount"] = "24.50"
    scope = refund_scope(sale, lines, ticket, items, snapshot, trade)
    assert scope == {"entries": [int(KM_ID)], "shipping": 0, "payment": 1125, "shipped": True, "full": False}
    changed = {**snapshot, "trade_lines": [dict(mappings[0], spec_id="SPEC-C"), mappings[1]]}
    trade["productItems"][0]["specId"] = "SPEC-C"
    assert refund_scope(sale, lines, ticket, items, changed, trade) == scope
    with pytest.raises(CustomException):
        refund_scope(sale, lines, ticket, items, {**snapshot, "trade_lines": []}, trade)
    trade["productItems"][0]["specId"] = "SPEC-A"
    mappings[1]["spec_id"] = "SPEC-A"
    with pytest.raises(CustomException):
        refund_scope(sale, lines, ticket, items, snapshot, trade)
    trade["tradeTerms"][0]["payStatus"] = 1
    assert payment_breakdown(trade) is None


@pytest.mark.parametrize("mode", ["ok", "lost", "disabled", "partial", "rejected", "missing", "voucher",
                                  "withdraw", "undo_ok", "undo_echo", "undo_unsupported", "undo_active",
                                  "undo_mismatch", "undo_legacy_failure", "undo_reapply", "undo_reapply_pending",
                                  "undo_reapply_other_refund", "undo_reapply_two_tickets", "ambiguous", "short", "supplier",
                                  "reorder", "merge", "stale", "unpaid"])
def test_paid_lifecycle(test_client, monkeypatch, mode):
    async def run():
        async with async_db_session() as db:
            monkeypatch.setattr(returns, "utcnow", lambda: NOW)
            row, raw, purchase, attempt = await scenario(db)
            row.state = attempt.state = "purchased"  # 已核对的原采购
            attempt.snapshot = {**attempt.snapshot, "buyer_login": "buyer"}
            attempt.platform_order_id = purchase.buyer_order_no = ALI_ID
            purchase.paid_at, purchase.trade_status = NOW, "waitsellersend"
            sale = await db.get(FicOrderModel, purchase.order_id)
            sale.paid_amount, sale.refund_status = Decimal("20"), "IN_PROGRESS"
            line = await db.scalar(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == sale.id))
            ticket = FicRefundModel(source_id="case", order_id=sale.id, source_sid=row.sid, shop_id=row.shop_id,
                                    platform_refund_id="original-platform-refund",
                                    aftersale_type="5", workorder_status="2", requested_amount=20,
                                    source_updated_at=NOW, synced_at=NOW)
            db.add(ticket)
            await db.flush()
            db.add(FicRefundDetailModel(refund_id=ticket.source_id, source_line_id="r", order_detail_id=line.id,
                                        requested_quantity=1 if mode == "partial" else 2))
            raw["isRefund"] = 1
            answer = detail()
            if mode == "ambiguous":
                answer["result"]["baseInfo"].pop("refund")
                monkeypatch.setattr(returns.ali1688_orders, "active_or_completed_refunds",
                                    AsyncMock(return_value={"result": {"opOrderRefundModels": [{"status": "waitselleragree"}]}}))
            if mode == "missing":
                answer["result"]["tradeTerms"] = []
            if mode == "merge":
                ticket.workorder_status = "11"
            if mode == "stale":
                raw["isRefund"] = 0
            monkeypatch.setenv("ORDER_DROPSHIP_REFUND_ENABLED", "0" if mode == "disabled" else "1")
            monkeypatch.setattr(returns.kuaimai_orders, "detail", AsyncMock(return_value=raw))
            monkeypatch.setattr(returns.ali1688_orders, "detail", AsyncMock(return_value=answer))
            monkeypatch.setattr(returns.ali1688_orders, "refund_reasons", AsyncMock(return_value=[
                {"id": 7, "name": "其他", "needVoucher": mode == "voucher", "noRefundCarriage": False}]))
            create = AsyncMock(return_value="TQ33", side_effect=TimeoutError if mode == "lost" else None)
            monkeypatch.setattr(returns.ali1688_orders, "create_refund", create)

            @asynccontextmanager
            async def session():
                yield SimpleNamespace(begin=db.begin_nested, get=db.get, scalar=db.scalar, scalars=db.scalars)

            monkeypatch.setattr(returns, "async_db_session", session)
            await db.flush()
            if mode == "unpaid":
                purchase.paid_at, purchase.trade_status = None, "closed"
                purchase.cancel_sales_refund_id, purchase.cancel_state = ticket.source_id, "confirmed"
                answer["result"]["baseInfo"].pop("payTime")
            else:
                if mode == "lost":
                    with pytest.raises(TimeoutError):
                        await returns.process(sale.id, NOW)
                await returns.process(sale.id, NOW)
                if mode in {"ambiguous", "disabled", "partial", "missing", "voucher", "merge", "stale"}:
                    create.assert_not_awaited()
                    assert purchase.aftersales_issue
                    return
                await returns.process(sale.id, NOW)
                create.assert_awaited_once()
                body = create.await_args.args[0]
                assert body["orderEntryIds"] == f"[{KM_ID}]" and body["applyPayment"] == "1125"
                assert body["applyCarriage"] == "200" and purchase.total_paid == Decimal("13.25")
                if mode == "lost":
                    assert purchase.aftersales_issue == returns.UNKNOWN
                    answer["result"]["baseInfo"]["refundId"] = "TQ33"
                status = {"rejected": "waitbuyermodify", "withdraw": "waitselleragree"}.get(mode, "refundsuccess")
                refund = {"refundId": "TQ33", "orderId": ALI_ID, "status": status,
                          "orderEntryIdList": [KM_ID], "applyPayment": 1125, "applyCarriage": 200,
                          "refundPayment": 1125, "refundCarriage": 0 if mode == "short" else 200}
                if mode.startswith("undo_"):
                    refund.update(status="waitselleragree" if mode != "undo_unsupported" else "waitbuyergoodsreturn",
                                  refundPayment=0, refundCarriage=0)
                    if mode == "undo_echo":
                        refund.update(refundPayment=1125, refundCarriage=200)
                    if mode == "undo_mismatch":
                        refund["orderEntryIdList"] = ["123"]
                monkeypatch.setattr(returns.ali1688_orders, "refund_detail",
                                    AsyncMock(return_value={"result": {"opOrderRefundModelDetail": refund}}))
                await sync_buyer_refunds(db, purchase, answer, NOW)
                assert await db.get(FicPurchaseRefundModel, "TQ33")
                if mode.startswith("undo_"):
                    from app.plugin.module_order import notification
                    from tests.module_order.test_notification import config

                    ticket.workorder_status = "10"
                    sale.refund_status = sale.refund_amount = None
                    if mode == "undo_active":
                        sale.refund_status = "IN_PROGRESS"
                    if mode == "undo_echo":
                        sale.platform = "1688"
                        ticket.platform_status = "304"
                        ticket.platform_refund_amount = ticket.system_refund_amount = Decimal("20")
                        purchase.trade_status = "waitbuyerreceive"
                    if mode == "undo_legacy_failure":
                        data = purchase.aftersales
                        purchase.aftersales = {**data, "cases": {
                            "case": {**data["cases"]["case"], "withdrawal": "failed"},
                        }}
                    await db.flush()
                    await returns.process(sale.id, NOW)
                    await db.refresh(purchase)
                    if mode == "undo_active":
                        assert "状态有冲突" in purchase.aftersales_issue
                    elif mode == "undo_mismatch":
                        assert "原申请不符" in purchase.aftersales_issue
                    else:
                        assert "手动撤销采购退款 TQ33" in purchase.aftersales_issue
                    sender = AsyncMock()
                    monkeypatch.setattr(notification, "notice_settings", lambda: config())
                    monkeypatch.setattr(notification, "send_group", sender)
                    await notification.notify_aftersales(db, None)
                    assert purchase.aftersales_issue in sender.await_args.args[1]
                    await db.flush()
                    await returns.process(sale.id, NOW)
                    assert purchase.aftersales_notice is None
                    if mode in {"undo_ok", "undo_echo", "undo_legacy_failure",
                                "undo_reapply", "undo_reapply_other_refund", "undo_reapply_two_tickets"}:
                        refund["status"] = "refundclose"
                        await sync_buyer_refunds(db, purchase, answer, NOW)
                        await returns.process(sale.id, NOW)
                        await db.refresh(purchase)
                        assert not purchase.aftersales_issue
                        assert purchase.aftersales["message"] == "采购退款已关闭，继续跟踪原采购"
                    if mode.startswith("undo_reapply"):
                        sale.refund_status = "IN_PROGRESS"
                        new_ticket = FicRefundModel(
                            source_id="new-case", order_id=sale.id, source_sid=row.sid, shop_id=row.shop_id,
                            platform_refund_id="new-platform-refund",
                            aftersale_type="5", workorder_status="2", requested_amount=20,
                            source_updated_at=NOW, synced_at=NOW,
                        )
                        db.add(new_ticket)
                        await db.flush()
                        db.add(FicRefundDetailModel(refund_id=new_ticket.source_id, source_line_id="new-line",
                                                   order_detail_id=line.id, requested_quantity=2))
                        if mode == "undo_reapply_two_tickets":
                            db.add(FicRefundModel(source_id="second-new", order_id=sale.id, workorder_status="2",
                                                  aftersale_type="5", source_updated_at=NOW, synced_at=NOW))

                        async def list_refunds(order_id, *, completed):
                            assert order_id == ALI_ID
                            rows = [{"refundId": "TQ33", "status": "refundclose"}] if completed else []
                            if mode == "undo_reapply_other_refund" and not completed:
                                rows.append({"refundId": "TQ44", "status": "waitselleragree"})
                            return {"result": {"opOrderRefundModels": rows}}

                        monkeypatch.setattr(returns.ali1688_orders, "active_or_completed_refunds", list_refunds)
                        await db.flush()
                        if mode == "undo_reapply":
                            create.return_value = "TQ44"
                        await returns.process(sale.id, NOW)
                        await db.refresh(purchase)
                        await returns.process(sale.id, NOW)
                        if mode == "undo_reapply":
                            assert create.await_count == 2
                            assert purchase.aftersales["cases"]["case"]["refund_no"] == "TQ33"
                            assert purchase.aftersales["cases"]["new-case"]["refund_no"] == "TQ44"
                        else:
                            create.assert_awaited_once()
                            assert purchase.aftersales_issue
                    assert row.state == attempt.state == "purchased" and attempt.active_sid == sale.sid
                    return
                if mode == "withdraw":
                    ticket.workorder_status = "10"
                await db.flush()
                await returns.reserve(db, sale.id, NOW)
                if mode in {"short", "withdraw", "rejected"}:
                    assert purchase.aftersales_issue
                    if mode == "short":
                        auth = SimpleNamespace(user=SimpleNamespace(id=7))
                        await resolve_issue(auth, db, purchase.key, Resolution(note="人工确认", issue=purchase.aftersales_issue))
                        await returns.reserve(db, sale.id, NOW)
                        assert not purchase.aftersales_issue and purchase.aftersales["cases"]["case"]["gap"] == 200
                    return
                assert not purchase.aftersales_issue
                if mode in {"ok", "lost"}:
                    return
            ticket.workorder_status = "10"
            sale.refund_status = sale.refund_amount = None
            raw["isRefund"] = 0
            purchase.trade_status = "closed"
            answer["result"]["baseInfo"].update(status="closed", closeReason="buyerCancel",
                closeOperateType="CLOSE_TRADE_BY_SELLER" if mode == "supplier" else "CLOSE_TRADE_BY_BUYER")
            monkeypatch.setattr(returns, "purchase_gate", lambda *_: None)
            monkeypatch.setattr(returns.OrderService, "classify", AsyncMock(return_value=("pending", "")))
            monkeypatch.setattr(returns, "read_linked_purchase", AsyncMock(return_value=(
                {"status": "GOODS_CLOSED", "sourceId": row.sid}, [], KM_ID)))
            await db.flush()
            await returns.reserve(db, sale.id, NOW)
            if mode == "supplier":
                assert purchase.aftersales_issue and attempt.active_sid
                return
            assert row.state == "pending" and not attempt.active_sid and attempt.state == "closed"
            await db.flush()
            assert not await refund_block(db, sale)
            row.checked_at = NOW
            row.validation = {"ok": True, "mode": "preflight", "draft_blocks": [], "draft_plan": {"quantity": 2}}
            monkeypatch.setattr("app.plugin.module_order.recovery.purchase_gate", lambda *_: None)
            await db.flush()
            new = await OrderRecovery(db).reserve(row.sid, draft=True)
            assert new.out_order_id == row.sid == attempt.out_order_id
            with pytest.raises(CustomException):
                await OrderRecovery(db).reserve(row.sid, draft=True)
            await db.rollback()

    asyncio.run(run())


def test_resolution_tracks_goods_not_shipping(test_client):
    async def run():
        async with async_db_session() as db:
            row, _, purchase, attempt = await scenario(db)
            row.state = attempt.state = "purchased"
            attempt.platform_order_id = purchase.buyer_order_no = ALI_ID
            attempt.snapshot = {**attempt.snapshot, "cost_total": "4.00"}
            purchase.trade_status = "waitbuyerpay"
            purchase.payable_amount, purchase.payable_shipping = Decimal("7"), Decimal("1")
            await db.flush()
            await returns.reserve(db, purchase.order_id, NOW)
            assert "涨价" in purchase.aftersales_issue
            auth = SimpleNamespace(user=SimpleNamespace(id=7))
            data = Resolution(note="核实本次货款", issue=purchase.aftersales_issue)
            await resolve_issue(auth, db, purchase.key, data)
            await db.refresh(purchase)
            for total, shipping in (("7.0000", "1"), ("8", "2")):
                purchase.payable_amount, purchase.payable_shipping = Decimal(total), Decimal(shipping)
                await db.flush()
                await returns.reserve(db, purchase.order_id, NOW)
                assert not purchase.aftersales_issue and not purchase.aftersales_notice
            purchase.payable_amount += Decimal("1")
            await db.flush()
            await returns.reserve(db, purchase.order_id, NOW)
            assert "涨价" in purchase.aftersales_issue and purchase.aftersales_notice
            assert len(purchase.aftersales["resolutions"]) == 1
            with pytest.raises(CustomException):
                await resolve_issue(auth, db, purchase.key, data)
            assert attempt.active_sid == row.sid and purchase.trade_status == "waitbuyerpay"
            await db.rollback()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["ok", "pending", "refused", "quantity", "spec", "offset", "missing", "duplicate"])
def test_external_refund_reconciliation(test_client, monkeypatch, mode):
    async def run():
        async with async_db_session() as db:
            row, raw, purchase, attempt = await scenario(db)
            row.state = attempt.state = "purchased"
            row.reason = returns.PURCHASE_SALES_REFUND
            attempt.snapshot = {**attempt.snapshot, "buyer_login": "buyer"}
            attempt.platform_order_id = purchase.buyer_order_no = ALI_ID
            purchase.paid_at = NOW
            purchase.trade_status = "waitsellersend" if mode == "pending" else "cancel"
            purchase.goods_paid = Decimal("11.25")
            purchase.shipping_paid, purchase.total_paid = Decimal("2"), Decimal("13.25")
            sale = await db.get(FicOrderModel, purchase.order_id)
            sale.paid_amount, sale.refund_status = Decimal("20"), "HAS_REFUNDED"
            line = await db.scalar(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == sale.id))
            db.add(FicRefundModel(source_id="case", order_id=sale.id, source_sid=row.sid, shop_id=row.shop_id,
                                  aftersale_type="5", workorder_status="2", platform_refund_amount=20,
                                  source_updated_at=NOW, synced_at=NOW))
            await db.flush()
            db.add(FicRefundDetailModel(refund_id="case", source_line_id="r", order_detail_id=line.id,
                                        requested_quantity=2))
            answer = detail()
            item = answer["result"]["productItems"][0]
            item.update(refundId="TQ33", refundStatus="REFUND_SUCCESS", status=purchase.trade_status)
            if mode == "spec":
                item["specId"] = "other"
            status = {"pending": "waitselleragree", "refused": "refundclose"}.get(mode, "refundsuccess")
            refund = {"refundId": "TQ33", "orderId": ALI_ID, "status": status,
                      "orderEntryIdList": [KM_ID], "orderEntryCountMap": {KM_ID: 1 if mode == "quantity" else 2},
                      "applyPayment": 1125, "applyCarriage": 200,
                      "refundPayment": 1124 if mode == "offset" else 1125,
                      "refundCarriage": 201 if mode == "offset" else 200}
            if mode == "ambiguous":
                answer["result"]["baseInfo"].pop("refund")
                monkeypatch.setattr(returns.ali1688_orders, "active_or_completed_refunds",
                                    AsyncMock(return_value={"result": {"opOrderRefundModels": [{"status": "waitselleragree"}]}}))
            if mode == "missing":
                refund.pop("refundCarriage")
            if mode == "duplicate":
                refund["orderEntryIdList"].append(KM_ID)
            monkeypatch.setattr(returns.ali1688_orders, "refund_detail",
                                AsyncMock(return_value={"result": {"opOrderRefundModelDetail": refund}}))
            monkeypatch.setenv("ORDER_DROPSHIP_REFUND_ENABLED", "1")
            create = AsyncMock(side_effect=AssertionError)
            monkeypatch.setattr(returns.ali1688_orders, "create_refund", create)
            await db.flush()
            for _ in range(2):
                await sync_buyer_refunds(db, purchase, answer, NOW)
                await db.flush()
                assert await returns.reserve(db, sale.id, NOW) is None
                assert purchase.aftersales["refund_source"] == "external"
                assert purchase.aftersales["external_verified"] == (mode == "ok")
                assert bool(purchase.aftersales_issue) == (mode not in {"ok", "pending"})
                assert bool(purchase.aftersales_notice) == bool(purchase.aftersales_issue)
                assert attempt.active_sid == sale.sid
            create.assert_not_awaited()
            assert len(list(await db.scalars(select(FicPurchaseRefundModel).where(
                FicPurchaseRefundModel.purchase_key == purchase.key)))) == 1
            await db.rollback()

    asyncio.run(run())


def test_new_sales_refund_checks_purchase_in_same_run(test_client, monkeypatch):
    from datetime import timedelta
    from app.plugin.module_ecommerce.fic_order import refund_sync
    from app.plugin.module_order import jobs

    async def run():
        async with async_db_session() as db:
            row, _, purchase, attempt = await scenario(db)
            attempt.state = "purchased"
            attempt.platform_order_id = ALI_ID
            progress = await refund_sync.checkpoint(db, "refund")
            progress.completed_through = NOW - timedelta(minutes=10)
            await db.flush()
            raw = {"id": "new", "sid": row.sid, "userId": row.shop_id, "status": 2,
                   "afterSaleType": 5, "modified": 1796083200000, "items": []}

            @asynccontextmanager
            async def session():
                yield SimpleNamespace(begin=db.begin_nested, begin_nested=db.begin_nested, get=db.get,
                                      scalar=db.scalar, scalars=db.scalars, add=db.add, flush=db.flush)

            monkeypatch.setattr(jobs, "async_db_session", session)
            monkeypatch.setattr(jobs.OrderService, "config",
                                AsyncMock(return_value=SimpleNamespace(payment_start=NOW - timedelta(hours=1))))
            monkeypatch.setattr(jobs, "utcnow", lambda: NOW)
            monkeypatch.setattr(refund_sync, "refund_page", AsyncMock(return_value=([raw], 1)))
            batch = AsyncMock()
            monkeypatch.setattr(jobs, "sync_purchase_batch", batch)
            await jobs.sync_sales_refunds.__wrapped__()
            batch.assert_awaited_once_with([purchase.order_id], NOW)
            monkeypatch.setattr(jobs, "utcnow", lambda: NOW + timedelta(minutes=10))
            await jobs.sync_sales_refunds.__wrapped__()
            batch.assert_awaited_once()
            await db.rollback()

    asyncio.run(run())
