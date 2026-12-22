"""采购售后。提交意图与外部请求分事务，结果不明只读回查。"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from os import getenv

from loguru import logger
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.infra.integration import ali1688_orders, kuaimai_orders
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_ecommerce.fic_order.model import (
    FicOrderDetailModel,
    FicOrderModel,
    FicPurchaseOrderModel,
    FicPurchaseRefundModel,
    FicRefundDetailModel,
    FicRefundModel,
    FicSyncCheckpointModel,
)
from app.plugin.module_ecommerce.fic_order.purchase_lookup import read_linked_purchase
from app.plugin.module_ecommerce.fic_order.purchase_sync import PURCHASE_PRICE_INCREASE_PREFIX, apply_buyer_view
from app.plugin.module_ecommerce.fic_order.query import OrderFilters, order_page
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.mapping.procurement import number

from .model import PurchaseAttemptModel, SourceOrderModel
from .refund_plan import check, match_lines, refund_body, refund_scope
from .repurchase import other_purchase, refund_block
from .service import (
    EXTERNAL_REFUND_DONE, EXTERNAL_REFUND_PENDING, EXTERNAL_REFUND_RESULTS,
    PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED, OrderService, purchase_gate, utcnow,
)

CLOSED = {"cancel", "terminated", "closed"}
UNKNOWN = "退款提交结果待核实，禁止重复申请"


@dataclass(frozen=True)
class WorkorderClosure:
    key: str
    ticket_id: str
    sid: str


WORKORDER_FAILED = "快麦售后工单 {ticket_id} 自动解决失败或结果不明，请在快麦人工核实并处理"
PRICE_UNVERIFIED = "采购商品金额、运费或成本未核实，请暂停付款并核对"


def record(row, message, *, issue=False, **values):
    data = row.aftersales or {}
    if data.get("message") != message or bool(row.aftersales_issue) != issue:
        values["updated"] = utcnow().isoformat()
        row.aftersales_notice = message
    row.aftersales = {**data, **values, "message": message}
    row.aftersales_issue = message if issue else None


def check_purchase_amount(row, snapshot):
    """交易已经生成，保留关联及防重占位，只提示人工暂停付款。"""
    if row.trade_status != "waitbuyerpay" or row.paid_at is not None:
        return
    # 旧版本金额是下单前的报价，不能替代规格成本。
    baseline = snapshot.get("cost_total")
    if baseline is None:
        lines = (snapshot.get("validation") or {}).get("lines") or []
        if lines and all(number(x.get("cost_price")) is not None and number(x.get("quantity")) for x in lines):
            baseline = sum(number(x["cost_price"]) * number(x["quantity"]) for x in lines)
    cost = number(baseline)
    total, shipping = number(row.payable_amount), number(row.payable_shipping)
    if cost is None or total is None or shipping is None or total < shipping:
        record(row, PRICE_UNVERIFIED, issue=True)
    elif total - shipping > cost:
        record(row, f"{PURCHASE_PRICE_INCREASE_PREFIX}货款 {total - shipping:.2f} 元高于成本 {cost:.2f} 元，请暂停付款并核对", issue=True)


async def recheck_pending_price(db, row, attempt):
    if row.paid_at or row.trade_status != "waitbuyerpay":
        return
    data = row.aftersales or {}
    issue = row.aftersales_issue
    if data.get("cases") or row.cancel_state or row.refund_sync_issue:
        return
    if issue and issue != PRICE_UNVERIFIED and not issue.startswith(PURCHASE_PRICE_INCREASE_PREFIX):
        return
    if data.get("resolution"):
        tickets = list(await db.scalars(select(FicRefundModel).where(FicRefundModel.order_id == row.order_id)))
        refunds = list(await db.scalars(select(FicPurchaseRefundModel).where(FicPurchaseRefundModel.purchase_key == row.key)))
        if data["resolution"]["signature"] == signature(row, tickets, refunds):
            return
        row.aftersales = {key: value for key, value in data.items() if key != "resolution"}
    check_purchase_amount(row, attempt.snapshot)


def match_case(case, refunds):
    if case.get("refund_no"):
        return next((r for r in refunds if r.refund_no == case["refund_no"]), None)
    matches = [r for r in refunds if sorted(r.entry_ids or []) == sorted(map(str, case["entries"]))
               and r.applied_amount is not None and r.applied_amount * 100 == case["payment"]
               and r.applied_shipping is not None and r.applied_shipping * 100 == case["carriage"]]
    return matches[0] if len(matches) == 1 else None


def closed_withdrawals(sale, tickets, refunds, cases):
    by_number = {refund.refund_no: refund for refund in refunds}
    withdrawn = {}
    for ticket in tickets:
        case = cases.get(ticket.source_id) or {}
        refund = by_number.get(case.get("refund_no"))
        if (ticket.workorder_status == "10" and ticket.source_sid == sale.sid and ticket.shop_id == sale.shop_id
                and case.get("status") == "refundclose" and refund and refund.platform_status == "refundclose"
                and sorted(refund.entry_ids or []) == sorted(map(str, case.get("entries", [])))
                and refund.applied_amount is not None and refund.applied_amount * 100 == case.get("payment")
                and (refund.applied_shipping or 0) * 100 == case.get("carriage")):
            withdrawn[ticket.source_id] = refund.refund_no
    return withdrawn


async def verify_no_other_refund(buyer, closed_numbers):
    for completed in (False, True):
        reply = await ali1688_orders.active_or_completed_refunds(buyer, completed=completed)
        refunds = (reply.get("result") or {}).get("opOrderRefundModels")
        check(not reply.get("errorCode") and not reply.get("error_code") and isinstance(refunds, list)
              and all(str(refund.get("refundId")) in closed_numbers
                      and str(refund.get("status")).lower() == "refundclose" for refund in refunds),
              "采购退款记录存在或查询结果不明，禁止重复申请")


def review(row, ticket, refunds, cases):
    case = cases[ticket.source_id]
    refund = match_case(case, refunds)
    if not refund:
        record(row, UNKNOWN, issue=True)
        return
    if (sorted(refund.entry_ids or []) != sorted(map(str, case["entries"]))
            or refund.applied_amount is None or refund.applied_amount * 100 != case["payment"]
            or (refund.applied_shipping or 0) * 100 != case["carriage"]):
        record(row, "退款明细或申请金额与原申请不符，请人工核实", issue=True)
        return
    case["refund_no"] = refund.refund_no
    status = refund.platform_status
    case["status"] = status
    row.aftersales = {**row.aftersales, "cases": cases}
    if status == "refundsuccess":
        if refund.refunded_amount is None or (case["shipping"] and refund.refunded_shipping is None):
            record(row, "退款成功，实际退款金额待核实", issue=True)
            return
        gap = case["payment"] + case["shipping"] - int((refund.refunded_amount + (refund.refunded_shipping or 0)) * 100)
        case["gap"] = gap
        if gap:
            record(row, f"采购退款存在差额 {gap / 100:.2f} 元，请核实", issue=True)
        elif ticket.workorder_status == "10" and (not case["full"] or row.trade_status not in CLOSED):
            record(row, "消费者撤销后采购已退款，待核实原交易是否关闭", issue=True)
        else:
            record(row, "采购退款到账，金额已核对")
    elif status == "refundclose" and ticket.workorder_status == "10" and row.trade_status not in CLOSED:
        if case.get("withdrawal"):
            case["withdrawal"] = "confirmed"
        record(row, "采购退款已关闭，继续跟踪原采购", cases=cases)
    elif ticket.workorder_status == "10" and status != "refundclose":
        return refund
    elif status in {"refundclose", "waitbuyermodify", "sellerrefuse", "refused"}:
        record(row, "供应商拒绝或退款关闭，禁止重复申请，请人工处理", issue=True)
    else:
        record(row, "采购退款处理中" + ("，已发货请人工拦截" if case["shipped"] else "")
               + ("，部分商品退款请核对" if not case["full"] else ""))


async def reconcile_external(db, sale, attempt, row, ticket, refunds):
    """订单 C23。外部退款仅比对和跟踪，不取得撤销、重购或重提权限。"""
    data = row.aftersales or {}
    evidence = data.get("external_check") or {}
    row.aftersales = {**data, "refund_source": "external", "external_verified": False}
    try:
        check(attempt.snapshot.get("buyer_login") and len(refunds) == 1 and ticket and ticket.workorder_status in {"2", "9", "12"}
              and ticket.aftersale_type in {"1", "5"} and ticket.source_sid == sale.sid
              and ticket.shop_id == sale.shop_id and sale.refund_status in {"IN_PROGRESS", "HAS_REFUNDED"},
              "外部采购退款与销售工单无法唯一对应，禁止重复申请")
        refund = refunds[0]
        check(refund.synced_at >= row.synced_at.replace(microsecond=0), "外部采购退款数据待更新，请核对")
        check(not row.cancel_state and not await other_purchase(db, sale.sid, row.key),
              "存在其他采购或取消申请，请核对外部退款")
        check(refund.platform_status in {"refundsuccess", "waitselleragree"},
              "外部采购退款被拒绝、关闭或状态待核实，禁止重复申请")
        check(row.paid_at and row.goods_paid and row.shipping_paid is not None and row.shipping_paid >= 0
              and row.goods_paid + row.shipping_paid == row.total_paid, "采购原实付未核实，禁止重复申请")
        lines = list(await db.scalars(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == sale.id)))
        details = list(await db.scalars(select(FicRefundDetailModel).where(FicRefundDetailModel.refund_id == ticket.source_id)))
        products = evidence.get("products", [])
        plan = match_lines(sale, lines, ticket, details, attempt.snapshot, products, row.trade_status,
                           (row.goods_paid, row.shipping_paid), False)
        entries = sorted(map(str, plan["entries"]))
        check(plan["full"] and sorted(refund.entry_ids or []) == entries and plan["payment"] == row.goods_paid * 100,
              "外部退款范围与整单采购不符，请人工核对")
        counts = evidence.get("counts", {}).get(refund.refund_no, {})
        check(sorted(counts) == entries and all(
            Decimal(counts[str(item.get("subItemIDString") or item.get("subItemID"))]) == Decimal(item["quantity"])
            and refund.refund_no in (item.get("refundId"), item.get("refundIdForAs")) for item in products
        ), "外部退款子单或数量不符，请人工核对")
        check(refund.applied_amount == row.goods_paid and refund.applied_shipping == row.shipping_paid,
              "外部退款申请货款或运费不符，请人工核对")
        if refund.platform_status == "refundsuccess":
            check(refund.refunded_amount == row.goods_paid and refund.refunded_shipping == row.shipping_paid,
                  "外部退款实退货款或运费存在差额，请人工核对")
            check(all("refundsuccess" in {str(item.get(k)).lower().replace("_", "")
                                         for k in ("refundStatus", "refundStatusForAs")} for item in products),
                  "外部退款与采购子单状态不一致，请人工核对")
            message = EXTERNAL_REFUND_DONE
        else:
            check(row.trade_status == "waitsellersend", "外部采购退款处理中，请核实发货并拦截")
            message = EXTERNAL_REFUND_PENDING
    except CustomException as exc:
        record(row, exc.msg, issue=True)
        return
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        record(row, "外部采购退款信息不完整，请人工核对", issue=True)
        return
    record(row, message, external_verified=refund.platform_status == "refundsuccess",
           external_ticket=ticket.source_id, external_refund=refund.refund_no)
    row.aftersales_notice = None
    source = await db.get(SourceOrderModel, sale.sid, with_for_update=True)
    if source and source.state == "purchased" and source.reason in EXTERNAL_REFUND_RESULTS | {PURCHASE_SALES_REFUND}:
        source.reason = message


async def reserve_workorder_closure(db, sale, row, ticket, refunds, now):
    if (not ticket or ticket.workorder_status == "9" or len(refunds) != 1
            or row.aftersales_issue or (row.aftersales or {}).get("workorder_closure", {}).get(ticket.source_id)):
        return
    # 只有已核对退款范围的申请，或已完整核对的外部全退，才能回写快麦。
    data = row.aftersales or {}
    case = data.get("cases", {}).get(ticket.source_id, {})
    refund = refunds[0]
    verified = (
        case.get("full") and case.get("gap") == 0 and case.get("status") == "refundsuccess"
        and case.get("refund_no") == refund.refund_no
    ) or (
        data.get("external_verified") and data.get("external_ticket") == ticket.source_id
        and data.get("external_refund") == refund.refund_no
    )
    if not verified:
        return
    await db.flush()
    result = await order_page(db, OrderFilters(order_no=sale.sid, shop_id=sale.shop_id,
                                               purchase_status="refund_settled"))
    if result["total"] != 1 or str(result["items"][0]["id"]) != str(sale.id):
        return
    closures = {**data.get("workorder_closure", {}),
                ticket.source_id: {"state": "reserved", "at": now.isoformat()}}
    row.aftersales = {**data, "workorder_closure": closures}
    return WorkorderClosure(row.key, ticket.source_id, sale.sid)


async def close_workorder_at_kuaimai(client, work):
    # 销售售后增量可能滞后于人工结案，提交前按工单号确认身份和状态。
    result = await client.list_aftersales({"id": work.ticket_id, "asVersion": 2, "pageNo": 1, "pageSize": 1})
    tickets = result.get("list") or []
    if result.get("success") is not True or len(tickets) != 1:
        return False
    ticket = tickets[0]
    if str(ticket.get("id")) != work.ticket_id or str(ticket.get("sid")) != work.sid:
        return False
    status = str(ticket.get("status"))
    if status == "9":
        return True
    if status not in {"2", "12"} or str(ticket.get("afterSaleType")) not in {"1", "5"}:
        return False
    return await client.resolve_aftersale(work.ticket_id)


async def submit_workorder_closure(work):
    try:
        accepted = await close_workorder_at_kuaimai(KuaimaiClient(None), work)
    except Exception as exc:
        logger.warning("快麦解决售后工单失败，类型 {}", type(exc).__name__)
        accepted = False
    async with async_db_session() as db, db.begin():
        row = await db.get(FicPurchaseOrderModel, work.key, with_for_update=True)
        data = row.aftersales or {}
        closures = data.get("workorder_closure", {})
        attempt = closures.get(work.ticket_id, {})
        row.aftersales = {**data, "workorder_closure": {
            **closures, work.ticket_id: {**attempt, "state": "accepted" if accepted else "failed"},
        }}
        if not accepted and attempt.get("state") != "failed":
            record(row, WORKORDER_FAILED.format(ticket_id=work.ticket_id), issue=True)


async def reserve(db, order_id, now, *, close_workorder=False):
    sale = await db.get(FicOrderModel, order_id, with_for_update=True)
    if not sale:
        return
    attempt = await db.scalar(select(PurchaseAttemptModel).where(
        PurchaseAttemptModel.active_sid == sale.sid, PurchaseAttemptModel.state == "purchased",
    ).with_for_update())
    if not attempt or not attempt.platform_order_id:
        return
    row = await db.scalar(select(FicPurchaseOrderModel).where(
        FicPurchaseOrderModel.order_id == order_id, FicPurchaseOrderModel.buyer_order_no == attempt.platform_order_id,
    ).with_for_update())
    if not row or row.synced_at < now.replace(microsecond=0):
        return
    if row.refund_sync_issue:
        record(row, "采购退款查询失败，请核实平台状态", issue=True)
        return
    tickets = list(await db.scalars(select(FicRefundModel).where(
        FicRefundModel.order_id == order_id).with_for_update()))
    refunds = list(await db.scalars(select(FicPurchaseRefundModel).where(
        FicPurchaseRefundModel.purchase_key == row.key)))
    data = row.aftersales or {}
    if data.get("resolution"):
        if data["resolution"]["signature"] == signature(row, tickets, refunds):
            return
        # 本次结案只覆盖当时的事实，保留历次说明，但不复用已失效的结案标记。
        data = {key: value for key, value in data.items() if key != "resolution"}
        row.aftersales = data
    if row.aftersales_issue == "采购退款查询失败，请核实平台状态":
        row.aftersales_issue = row.aftersales_notice = None
        row.aftersales = {**data, "message": "采购退款查询已恢复"}
    cases = {k: dict(v) for k, v in data.get("cases", {}).items()}
    withdrawn = closed_withdrawals(sale, tickets, refunds, cases)
    closed_numbers = set(withdrawn.values())
    active_cases = cases.keys() - withdrawn.keys()
    refunds = [refund for refund in refunds if refund.refund_no not in closed_numbers]
    current = [t for t in tickets if t.workorder_status != "10" or t.source_id in cases
               or t.source_id == row.cancel_sales_refund_id]
    current = [ticket for ticket in current if ticket.source_id not in withdrawn]
    if len(current) > 1 or any(t.workorder_status == "11" for t in current):
        record(row, "多笔或合并售后工单，须人工核实退款范围", issue=True)
        return
    ticket = current[0] if current else None
    if (ticket and ticket.workorder_status not in {"9", "10"}
            and sale.refund_status == "HAS_REFUNDED" and len(refunds) == 1
            and refunds[0].platform_status == "refundsuccess"):
        closure = data.get("workorder_closure", {}).get(ticket.source_id, {})
        if closure.get("state") == "failed":
            return
        if closure.get("state") == "reserved":
            if closure["at"] <= (now - timedelta(minutes=10)).isoformat():
                row.aftersales = {**data, "workorder_closure": {
                    **data["workorder_closure"], ticket.source_id: {**closure, "state": "failed"},
                }}
                record(row, WORKORDER_FAILED.format(ticket_id=ticket.source_id), issue=True)
            return
    if (ticket and ticket.workorder_status in {"2", "9", "12"} and not active_cases and row.paid_at
            and sale.refund_status not in {"IN_PROGRESS", "HAS_REFUNDED"}):
        # 售后工单可能比销售增量先到。只补读本主单，不能靠工单推断实时销售状态。
        from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order

        fresh = await kuaimai_orders.detail(sale.sid)
        if (str(fresh.get("sid")) != sale.sid or str(fresh.get("userId")) != sale.shop_id
                or not (fresh.get("isRefund") in (1, "1") or fresh.get("hasRefunded") in (1, "1"))):
            record(row, "销售退款与工单状态不一致，请人工核对", issue=True)
            return
        await sync_sales_order(db, fresh, now)
        await db.flush()
        if sale.refund_status not in {"IN_PROGRESS", "HAS_REFUNDED"}:
            record(row, "销售退款与工单状态不一致，请人工核对", issue=True)
            return
    if ticket and ticket.source_id in cases:
        if len(refunds) > 1:
            record(row, "采购存在多笔退款，需核对金额及关联", issue=True)
            return
        pending = review(row, ticket, refunds, cases)
        if pending:
            notify_manual_withdrawal(sale, row, pending)
            return
        if row.aftersales_issue or ticket.workorder_status != "10" or cases[ticket.source_id]["status"] == "refundclose":
            if close_workorder:
                return await reserve_workorder_closure(db, sale, row, ticket, refunds, now)
            return
    elif active_cases:
        record(row, "原退款申请关联异常，请人工核对", issue=True)
        return
    elif refunds:
        if ticket and ticket.workorder_status == "10" and len(refunds) == 1:
            refund = refunds[0]
            if refund.platform_status not in {"refundsuccess", "refundclose"}:
                notify_manual_withdrawal(sale, row, refund)
                return
            if refund.platform_status == "refundclose" and row.trade_status not in CLOSED:
                record(row, "采购退款已关闭，继续跟踪原采购")
                return
        await reconcile_external(db, sale, attempt, row, ticket, refunds)
        if close_workorder:
            return await reserve_workorder_closure(db, sale, row, ticket, refunds, now)
        return
    if row.trade_status in CLOSED:
        if row.cancel_state == "confirmed" and ticket and ticket.workorder_status != "10":
            record(row, "原未付款采购已取消")
        elif not ticket or (row.cancel_state != "confirmed" and not cases):
            record(row, "原采购关闭原因待核对，禁止自动重购", issue=True)
        elif ticket.workorder_status == "10":
            await requeue(db, sale, attempt, row, ticket, refunds, now)
        return
    if not ticket or ticket.workorder_status == "10":
        if sale.refund_status and not ticket:
            record(row, "销售退款缺少可关联工单，请人工核实", issue=True)
            return
        if row.aftersales_issue in {"销售已申请退款，请勿付款，待确认能否整单取消", "已付款采购需退款，自动退款未启用，请人工处理",
                                     "销售退款缺少可关联工单，请人工核实"} and not sale.refund_status:
            record(row, "销售退款已解除，继续跟踪原采购")
        if attempt.method == "system" and (attempt.snapshot.get("buyer_login") or "cost_total" in attempt.snapshot):
            check_purchase_amount(row, attempt.snapshot)
        return
    if row.trade_status == "waitbuyerpay":
        if not row.cancel_state:
            record(row, "销售已申请退款，请勿付款，待确认能否整单取消", issue=True)
        return
    if getenv("ORDER_DROPSHIP_REFUND_ENABLED") != "1":
        record(row, "已付款采购需退款，自动退款未启用，请人工处理", issue=True)
        return
    try:
        progress = await db.get(FicSyncCheckpointModel, "refund")
        check(progress and progress.completed_through and progress.completed_through >= utcnow() - timedelta(minutes=15),
              "销售退款同步进度待核实")
        check(not await other_purchase(db, sale.sid, row.key), "同一主单存在其他未核实采购，暂停自动退款")
        check(not row.cancel_state and ticket.workorder_status in {"2", "9", "12"} and row.paid_at
              and ticket.shop_id == sale.shop_id and ticket.source_sid == sale.sid, "售后归属、付款或取消状态待核实")
        if withdrawn:
            old_platform_ids = {old.platform_refund_id for old in tickets if old.source_id in withdrawn}
            check(ticket.platform_refund_id and None not in old_platform_ids and "" not in old_platform_ids
                  and ticket.platform_refund_id not in old_platform_ids, "新旧销售退款单号未能区分，请人工核对")
        lines = list(await db.scalars(select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == sale.id)))
        details = list(await db.scalars(select(FicRefundDetailModel).where(
            FicRefundDetailModel.refund_id == ticket.source_id).with_for_update()))
        raw = await kuaimai_orders.detail(sale.sid)
        children = (raw.get("orders") or []) + (raw.get("closeOrders") or [])
        check(str(raw.get("sid")) == sale.sid and str(raw.get("userId")) == sale.shop_id
              and len(children) == len(lines) and {str(x.get("id")) for x in children} == {x.source_detail_id for x in lines}
              and (raw.get("isRefund") in (1, "1") or raw.get("hasRefunded") in (1, "1")),
              "快麦实时退款或销售明细有变动")
        quantities = {line.source_detail_id: line.quantity for line in lines}
        check(all(number(x.get("num")) == quantities[str(x["id"])] for x in children),
              "最新销售子单数量已变化")
        returning = {d.order_detail_id for d in details}
        by_source = {line.source_detail_id for line in lines if line.id in returning}
        flagged = {str(x["id"]) for x in children if x.get("isRefund") in (1, "1")
                   or x.get("refundStatus") in ("WAIT_SELLER_AGREE", "SUCCESS", "REFUND_SUCCESS")}
        check((not flagged and len(returning) == len(lines)) or flagged == by_source,
              "最新销售退款子单与工单不一致")
        buyer = row.buyer_order_no
        answer = await ali1688_orders.detail(buyer)
        apply_buyer_view(row, buyer, answer)
        trade = answer["result"]
        check(attempt.snapshot.get("buyer_login") and trade["baseInfo"].get("buyerLoginId") == attempt.snapshot["buyer_login"],
              "买家身份待核对")
        no_refund = {"", "norefund", "no_refund"}
        for item in [trade["baseInfo"], *trade["productItems"]]:
            known_closed = any(str(item.get(key)) in closed_numbers for key in ("refundId", "refundIdForAs"))
            statuses = no_refund | {"refundclose", "refundclosed", "refund_closed"} if known_closed else no_refund
            check(all(item.get(key) in (None, "", 0, "0") or str(item[key]) in closed_numbers
                      for key in ("refundId", "refundIdForAs"))
                  and (known_closed or item.get("refund") in (None, "", 0, "0"))
                  and all(str(item.get(key) or "").lower() in statuses for key in ("refundStatus", "refundStatusForAs")),
                  "采购已有退款或退款状态待核对")
        # 交易详情未给出明确的退款标识时，不能把缺失字段当作无退款。
        if closed_numbers or (trade["baseInfo"].get("refund") in (None, "")
                              and not all(x.get("refundStatus") for x in trade["productItems"])):
            await verify_no_other_refund(buyer, closed_numbers)
        scope = refund_scope(sale, lines, ticket, details, attempt.snapshot, trade)
        body = await refund_body(buyer, scope)
    except CustomException as exc:
        record(row, exc.msg, issue=True)
        return
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        record(row, "采购退款依据不完整，需人工核对", issue=True)
        return
    cases[ticket.source_id] = {**scope, "carriage": int(body["applyCarriage"]), "created": now.isoformat(),
                               "status": "reserved"}
    record(row, UNKNOWN, issue=True, cases=cases)
    return row.key, ticket.source_id, body


async def requeue(db, sale, attempt, row, ticket, refunds, now):
    # 快麦已合并工单不是消费者撤销；还需实时来源、已关闭的原交易与退款到账证据。
    if (sale.is_cancelled or sale.refund_status or ticket.workorder_status != "10"
            or ticket.source_sid != sale.sid or ticket.shop_id != sale.shop_id
            or ticket.platform_refund_amount or ticket.system_refund_amount or sale.refund_amount):
        record(row, "销售退款尚未确认撤销，禁止重购", issue=True)
        return
    if row.paid_at:
        cases = (row.aftersales or {}).get("cases", {})
        case = cases.get(ticket.source_id, {})
        if (not case.get("full") or case.get("gap") != 0 or case.get("status") != "refundsuccess"
                or len(refunds) != 1 or refunds[0].refund_no != case.get("refund_no")):
            record(row, "原采购未确认全额退款，禁止重购", issue=True)
            return
    elif row.cancel_state != "confirmed" or refunds:
        record(row, "原采购未确认由买家取消，禁止重购", issue=True)
        return
    config = await OrderService(db).config()
    store = await db.scalar(select(StoreModel).where(
        StoreModel.kuaimai_shop_id == sale.shop_id, StoreModel.is_deleted.is_(False)))
    progress = await db.get(FicSyncCheckpointModel, "refund")
    if (purchase_gate(config, store) or not progress or not progress.completed_through
            or progress.completed_through < now - timedelta(minutes=15)):
        record(row, "原采购已关闭，等待开关、时段和退款同步允许后复核重购")
        return
    source = await db.get(SourceOrderModel, sale.sid, with_for_update=True)
    if (not source or source.state != "purchased" or source.reason == PURCHASE_SOURCE_CHANGED
            or source.shop_id != sale.shop_id or attempt.sid != sale.sid or attempt.active_sid != sale.sid
            or await other_purchase(db, sale.sid, row.key)):
        record(row, "来源或关联采购有变化，请人工复核重购", issue=True)
        return
    answer = await ali1688_orders.detail(row.buyer_order_no)
    apply_buyer_view(row, row.buyer_order_no, answer, now=now)
    base = answer["result"]["baseInfo"]
    if (row.trade_status not in CLOSED or not attempt.snapshot.get("buyer_login") or base.get("buyerLoginId") != attempt.snapshot["buyer_login"]
            or base.get("closeOperateType") not in (None, "", "CLOSE_TRADE_BY_BUYER")
            or (not row.paid_at and base.get("closeReason") != "buyerCancel")
            or (row.paid_at and base.get("closeReason") != "buyerCancel" and not (
                base.get("closeReason") == "other" and base.get("closeOperateType") == "CLOSE_TRADE_BY_BUYER"))):
        record(row, "关单原因或买家身份未核实，禁止自动重购", issue=True)
        return
    if row.km_purchase_code:
        header, _, km_id = await read_linked_purchase(KuaimaiClient(None), row.km_purchase_code)
        if (km_id != row.km_purchase_id or header.get("status") != "GOODS_CLOSED"
                or str(header.get("sourceId")) != sale.sid or row.km_purchase_code != attempt.snapshot.get("km_purchase_code")):
            record(row, "快麦原采购单未确认关闭，禁止重购", issue=True)
            return
        row.erp_status = "GOODS_CLOSED"
    raw = await kuaimai_orders.detail(sale.sid)
    state, _ = await OrderService(db).classify(raw, config.payment_start)
    if (state != "pending" or str(raw.get("sid")) != sale.sid or str(raw.get("userId")) != sale.shop_id
            or raw.get("hasRefunded") in (1, "1") or raw.get("isRefund") not in (0, "0", False)):
        record(row, "快麦销售单尚未恢复可采购状态", issue=True)
        return
    attempt.snapshot = {**attempt.snapshot, "withdrawn_ticket": ticket.source_id}
    attempt.state, attempt.active_sid, attempt.updated_at = "closed", None, now
    source.state, source.reason = "pending", "消费者撤销退款，旧采购已关闭，等待整单重新预检"
    source.checked_at = source.validation = source.notification = None
    source.retry_version += 1
    record(row, "原采购已关闭，已按原销售单号重新排队，须重新核价", released=True)


def notify_manual_withdrawal(sale, purchase, refund):
    if sale.refund_status or sale.refund_amount or sale.is_cancelled:
        record(purchase, "销售退款撤销状态有冲突，请人工核对销售和采购退款", issue=True)
    else:
        record(purchase, f"消费者已撤销退款，请在 1688 买家端手动撤销采购退款 {refund.refund_no}", issue=True)


async def process(order_id, now):
    enabled = getenv("ORDER_DROPSHIP_REFUND_ENABLED") == "1"
    async with async_db_session() as db, db.begin():
        work = await reserve(db, order_id, now, close_workorder=enabled)
    if not work or not enabled:
        return
    if isinstance(work, WorkorderClosure):
        return await submit_workorder_closure(work)
    key, source_id, body = work
    refund_no = await ali1688_orders.create_refund(body)
    async with async_db_session() as db, db.begin():
        row = await db.get(FicPurchaseOrderModel, key, with_for_update=True)
        cases = {k: dict(v) for k, v in row.aftersales["cases"].items()}
        case = cases[source_id]
        if case["status"] == "reserved":
            case.update(refund_no=refund_no, status="submitted")
            record(row, "采购退款已申请，等待核实" + ("，请拦截发货" if case["shipped"] else "")
                   + ("，部分商品请核对" if not case["full"] else ""), cases=cases)


def signature(row, tickets, refunds):
    result = [
        row.trade_status,
        sorted([t.source_id, t.workorder_status, str(t.platform_refund_amount)] for t in tickets),
        sorted([r.refund_no, r.platform_status, str(r.refunded_amount), str(r.refunded_shipping)] for r in refunds),
    ]
    if row.trade_status == "waitbuyerpay":
        # 货款变化需重新比价，运费单独变动不影响结案。兼容数据库回读的小数位数。
        total, shipping = number(row.payable_amount), number(row.payable_shipping)
        known = total is not None and shipping is not None and total >= shipping
        result.append(format((total - shipping).normalize(), "f") if known else None)
    return result
