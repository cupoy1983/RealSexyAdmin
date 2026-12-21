"""整单退款触发的未付款采购取消。提交前持久化意图，未知结果留待回查。"""

from datetime import timedelta

from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.infra.integration import ali1688_orders, kuaimai_orders
from app.plugin.module_ecommerce.fic_order.model import (
    FicOrderDetailModel,
    FicOrderModel,
    FicPurchaseOrderModel,
    FicRefundDetailModel,
    FicRefundModel,
    FicSyncCheckpointModel,
)
from app.plugin.module_ecommerce.fic_order.purchase_sync import apply_buyer_view

from .repurchase import history
from .service import utcnow


async def cancellation_candidates(db, order_ids):
    purchase, sale = FicPurchaseOrderModel, FicOrderModel
    return list(await db.scalars(select(purchase.key).join(sale, sale.id == purchase.order_id).where(
        purchase.cancel_state.is_(None), purchase.trade_status == "waitbuyerpay", purchase.paid_at.is_(None),
        sale.id.in_(order_ids), sale.refund_status.in_(("IN_PROGRESS", "HAS_REFUNDED")),
    ).order_by(purchase.synced_at, purchase.key)))


async def _refund_scope(db, sale):
    previous = {a.platform_order_id for a in await history(db, sale.sid)}
    count = sum(1 for row in await db.scalars(select(FicPurchaseOrderModel).where(
        FicPurchaseOrderModel.order_id == sale.id,
    )) if row.buyer_order_no not in previous or row.trade_status not in {"closed", "cancel", "terminated"})
    if count != 1 or sale.paid_amount is None or sale.paid_amount <= 0:
        return None
    lines = dict((await db.execute(select(FicOrderDetailModel.id, FicOrderDetailModel.source_detail_id).where(
        FicOrderDetailModel.order_id == sale.id,
    ))).all())
    withdrawn = {a.snapshot["withdrawn_ticket"] for a in await history(db, sale.sid)}
    tickets = list(await db.scalars(select(FicRefundModel).where(
        FicRefundModel.order_id == sale.id, FicRefundModel.source_id.not_in(withdrawn)).with_for_update()))
    if len(tickets) != 1:
        return None
    refund = tickets[0]
    if (refund.workorder_status in (None, "10", "11")
            or (refund.platform_refund_amount or refund.requested_amount) != sale.paid_amount or not lines):
        return None
    target_ids = set(await db.scalars(select(FicRefundDetailModel.order_detail_id).where(
        FicRefundDetailModel.refund_id == refund.source_id,
    )))
    return (refund.source_id, set(lines.values())) if target_ids == set(lines) else None


async def reserve_cancellation(db, key):
    now = utcnow()
    progress = await db.get(FicSyncCheckpointModel, "refund")
    if not progress or not progress.completed_through or progress.completed_through < now - timedelta(minutes=15):
        return None
    purchase = await db.get(FicPurchaseOrderModel, key, with_for_update=True)
    if (not purchase or purchase.cancel_state or not purchase.buyer_order_no
            or purchase.trade_status != "waitbuyerpay" or purchase.paid_at is not None):
        return None
    sale = await db.get(FicOrderModel, purchase.order_id)
    scope = await _refund_scope(db, sale)
    if not scope:
        return None
    refund_id, expected_lines = scope
    raw = await kuaimai_orders.detail(sale.sid)
    source_ids = {str(line.get("id") or "") for line in (raw.get("orders") or []) + (raw.get("closeOrders") or [])}
    if (str(raw.get("userId") or "") != sale.shop_id or source_ids != expected_lines
            or (raw.get("isRefund") not in (1, "1") and raw.get("hasRefunded") not in (1, "1"))):
        return None
    buyer = purchase.buyer_order_no
    response = await ali1688_orders.detail(buyer)
    apply_buyer_view(purchase, buyer, response, now=now)
    base = response["result"]["baseInfo"]
    if (purchase.trade_status != "waitbuyerpay" or purchase.paid_at is not None
            or base.get("payTime") or base.get("payTimeStr")):
        return None
    purchase.cancel_state = "reserved"
    purchase.cancel_requested_at = now
    purchase.cancel_sales_refund_id = refund_id
    return buyer


async def cancel_one(key):
    async with async_db_session() as db, db.begin():
        buyer = await reserve_cancellation(db, key)
    if buyer is None:
        return
    state = "submitted"
    try:
        await ali1688_orders.cancel_unpaid(buyer)
    except CustomException:
        state = "needs_review"
    async with async_db_session() as db, db.begin():
        row = await db.get(FicPurchaseOrderModel, key, with_for_update=True)
        if row.cancel_state == "reserved":
            row.cancel_state = state
