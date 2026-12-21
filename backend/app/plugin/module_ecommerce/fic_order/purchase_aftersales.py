"""基于已同步记录给出采购售后建议。外部操作前仍须回查交易。"""

from sqlalchemy import func, select

from .model import FicOrderDetailModel, FicPurchaseOrderModel, FicRefundDetailModel, FicRefundModel


def suggest_action(sale, purchase, refund, covers_sale):
    if refund.workorder_status in {"10", "11"}:
        return "核对供应商退款是否已发起，再决定继续原采购或复核重购"
    if not purchase.buyer_order_no:
        return "需核实 1688 交易号，人工处理"
    if not covers_sale:
        return "需核对退款商品、数量和金额；部分金额退款交人工"
    if sale.refund_status not in {"IN_PROGRESS", "HAS_REFUNDED"}:
        return "需重新核对销售平台退款状态"
    state = (purchase.trade_status or "").lower()
    if state == "waitbuyerpay" and purchase.paid_at is None:
        return "整单未付款，回查后可尝试取消"
    if purchase.total_paid is not None and purchase.paid_at is not None:
        if state == "waitsellersend":
            return "整单已付款，回查后按实付申请退款"
        if state in {"waitbuyerreceive", "success", "confirm_goods"}:
            return "核实可申请退款后协助拦截或退货，并通知代发群"
    return "采购付款或交易状态待核实"


async def purchase_aftersales(db, purchase, sale):
    ids = set(await db.scalars(select(FicOrderDetailModel.id).where(FicOrderDetailModel.order_id == sale.id)))
    rows = (await db.execute(select(FicRefundModel, FicRefundDetailModel).outerjoin(
        FicRefundDetailModel, FicRefundDetailModel.refund_id == FicRefundModel.source_id,
    ).where(FicRefundModel.order_id == sale.id).order_by(FicRefundModel.source_updated_at.desc()))).all()
    groups = {}
    for refund, line in rows:
        entry = groups.setdefault(refund.source_id, (refund, set()))
        entry[1].add(line.order_detail_id if line else None)
    purchase_count = await db.scalar(select(func.count()).select_from(FicPurchaseOrderModel).where(
        FicPurchaseOrderModel.order_id == sale.id,
    )) if groups else 0
    return [{
        "sales_refund_id": refund.platform_refund_id or refund.source_id,
        "sales_refund_status": refund.platform_status or refund.workorder_status,
        "suggestion": suggest_action(sale, purchase, refund, (
            purchase_count == 1 and bool(ids) and ids == detail_ids and sale.paid_amount is not None
            and sale.paid_amount > 0 and refund.platform_refund_amount == sale.paid_amount
        )),
    } for refund, detail_ids in groups.values()]
