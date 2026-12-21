"""只放行因已撤销售后而关闭、且两侧已核实的历史采购。"""

from sqlalchemy import and_, or_, select

from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicPurchaseOrderModel, FicRefundModel

from .model import PurchaseAttemptModel


def unresolved_draft_attempt():
    attempt = PurchaseAttemptModel
    return ~and_(attempt.state == "draft_not_sent", attempt.active_sid.is_(None),
                 attempt.platform_order_id.is_(None))


async def history(db, sid):
    attempts = list(await db.scalars(select(PurchaseAttemptModel).where(
        PurchaseAttemptModel.sid == sid, PurchaseAttemptModel.active_sid.is_(None))))
    return [a for a in attempts if a.state == "closed" and a.snapshot.get("withdrawn_ticket")
            and a.platform_order_id]


async def previous_codes(db, sid):
    return {a.snapshot["km_purchase_code"] for a in await history(db, sid) if a.snapshot.get("km_purchase_code")}


async def refund_block(db, order):
    withdrawn = {a.snapshot["withdrawn_ticket"] for a in await history(db, order.sid)}
    tickets = list(await db.scalars(select(FicRefundModel).where(or_(
        FicRefundModel.order_id == order.id,
        (FicRefundModel.source_sid == order.sid) & (FicRefundModel.shop_id == order.shop_id),
    )).with_for_update()))
    if not tickets:
        return bool(withdrawn)
    if order.refund_status or order.refund_amount or not withdrawn.issubset({t.source_id for t in tickets}):
        return True
    return any(t.workorder_status != "10" or t.order_id != order.id or t.shop_id != order.shop_id
               or t.source_sid != order.sid or t.platform_refund_amount or t.system_refund_amount for t in tickets)


async def other_purchase(db, sid, exclude=None):
    past = await history(db, sid)
    released = {a.platform_order_id: a.snapshot.get("km_purchase_code") for a in past}
    rows = await db.scalars(select(FicPurchaseOrderModel).join(
        FicOrderModel, FicPurchaseOrderModel.order_id == FicOrderModel.id,
    ).where(FicOrderModel.sid == sid))
    for row in rows:
        if row.key == exclude:
            continue
        if (row.buyer_order_no not in released or released[row.buyer_order_no] != row.km_purchase_code
                or row.trade_status not in {"closed", "cancel", "terminated"} or row.aftersales_issue
                or row.refund_sync_issue or (row.km_purchase_code and row.erp_status != "GOODS_CLOSED")):
            return True
    return False
