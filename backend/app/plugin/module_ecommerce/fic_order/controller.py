from typing import Annotated, Literal

from fastapi.routing import APIRoute

from fastapi import APIRouter, Depends, Path, Query, Security
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter
from app.core.exceptions import CustomException
from app.core.router_class import OperationLogRoute

from .mobile import reveal, summary as mobile_summary
from .model import FicOrderModel, FicPurchaseDetailModel, FicPurchaseOrderModel, FicPurchaseRefundModel, FicRefundModel
from .purchase_aftersales import purchase_aftersales
from .query import OrderFilters, _amount, _instant, filter_options, order_lines, order_page

router = APIRouter(prefix="/order-processing", tags=["订单处理"], route_class=OperationLogRoute)
ReadOrders = Annotated[AuthSchema, Security(AuthPermission(["module_order:query"]))]
Db = Annotated[AsyncSession, Depends(db_getter)]
ManageOrders = Annotated[AuthSchema, Security(AuthPermission(["module_order:sync"]))]


@router.get("/list", summary="订单处理列表")
async def list_orders(auth: ReadOrders, db: Db, filters: Annotated[OrderFilters, Query()]):
    return SuccessResponse(data=await order_page(db, filters))


@router.get("/options", summary="订单处理筛选选项")
async def options(auth: ReadOrders, db: Db):
    return SuccessResponse(data=await filter_options(db))


@router.get("/lines/{sid}", summary="订单子单和销售退款")
async def lines(auth: ReadOrders, db: Db, sid: Annotated[str, Path(min_length=1, max_length=64)]):
    return SuccessResponse(data=await order_lines(db, sid))


@router.get("/purchases", summary="关联代发采购列表")
async def purchases(
    auth: ReadOrders, db: Db,
    tab: Annotated[str, Query(pattern="^(all|unpaid|exception)$")] = "all",
    keyword: Annotated[str, Query(max_length=128)] = "",
    page_no: Annotated[int, Query(ge=1)] = 1,
):
    purchase, sale = FicPurchaseOrderModel, FicOrderModel
    stmt = select(purchase, sale.sid).join(sale, purchase.order_id == sale.id)
    if tab == "unpaid":
        stmt = stmt.where(purchase.trade_status == "waitbuyerpay", purchase.cancel_state.is_(None))
    elif tab == "exception":
        stmt = stmt.where(or_(
            purchase.mobile_conflict.is_(True), purchase.aftersales_issue.is_not(None),
            (purchase.erp_status == "GOODS_CLOSED") & purchase.buyer_order_no.is_(None),
            purchase.refund_sync_issue.is_(True),
            purchase.cancel_state.in_(("reserved", "submitted", "needs_review")),
        ))
    if keyword:
        stmt = stmt.where(or_(
            sale.sid == keyword, purchase.km_purchase_code == keyword,
            purchase.km_external_code == keyword, purchase.buyer_order_no == keyword,
        ))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await db.execute(stmt.order_by(purchase.synced_at.desc(), purchase.key).offset((page_no - 1)*20).limit(20))).all()
    return SuccessResponse(data={"total": total, "items": [{
        **mobile_summary(row), "mobile_conflict": row.mobile_conflict,
        "key": row.key, "sid": sid, "km_purchase_code": row.km_purchase_code, "buyer_order_no": row.buyer_order_no,
        "aftersales_message": (row.aftersales or {}).get("message"), "aftersales_issue": row.aftersales_issue,
        "method": row.method, "erp_status": row.erp_status, "trade_status": row.trade_status, "cancel_state": row.cancel_state,
        "booked_amount": _amount(row.booked_amount), "payable_amount": _amount(row.payable_amount),
        "goods_paid": _amount(row.goods_paid),
        "shipping_paid": _amount(row.shipping_paid), "total_paid": _amount(row.total_paid),
        "paid_at": _instant(row.paid_at), "synced_at": _instant(row.synced_at),
    } for row, sid in rows]})


class Resolution(BaseModel):
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    issue: str = Field(min_length=1, max_length=256)


@router.post("/purchases/{key}/resolve", summary="记录采购异常结案，不修改平台结果")
async def resolve_issue(auth: ManageOrders, db: Db, key: str, data: Resolution):
    from app.plugin.module_order.purchase_returns import signature, utcnow

    row = await db.get(FicPurchaseOrderModel, key, with_for_update=True)
    if not row or row.aftersales_issue != data.issue:
        raise CustomException(msg="异常状态已变化，请刷新")
    tickets = list(await db.scalars(select(FicRefundModel).where(FicRefundModel.order_id == row.order_id)))
    refunds = list(await db.scalars(select(FicPurchaseRefundModel).where(FicPurchaseRefundModel.purchase_key == key)))
    history = row.aftersales or {}
    item = {"actor": auth.user.id, "time": _instant(utcnow()), "note": data.note, "issue": data.issue}
    row.aftersales = {**history, "resolutions": [*history.get("resolutions", []), item],
                      "resolution": {"signature": signature(row, tickets, refunds)}, "message": "异常已人工结案"}
    row.aftersales_issue = row.aftersales_notice = None
    await db.flush()
    return SuccessResponse(msg="已记录结案，交易与退款金额保持原值")


def _refund_detail(row: FicPurchaseRefundModel) -> dict:
    """平台在审批中也可能回传 refundPayment，只有成功回执能确认实退金额。"""
    data = {"refund_no": row.refund_no, "status": row.platform_status, "updated_at": _instant(row.status_updated_at)}
    for prefix in ("applied", "refunded"):
        visible = prefix == "applied" or row.platform_status == "refundsuccess"
        goods = getattr(row, f"{prefix}_amount") if visible else None
        shipping = getattr(row, f"{prefix}_shipping") if visible else None
        total = goods + shipping if goods is not None and shipping is not None else None
        for field, value in (("amount", goods), ("shipping", shipping), ("total", total)):
            data[f"{prefix}_{field}"] = format(value, ".2f") if value is not None else None
    return data


@router.get("/purchases/{key}/lines", summary="关联采购商品、物流及销售售后")
async def purchase_lines(auth: ReadOrders, db: Db, key: Annotated[str, Path(min_length=1, max_length=72)]):
    purchase = await db.get(FicPurchaseOrderModel, key)
    if purchase is None:
        raise CustomException(msg="采购记录不存在")
    sale = await db.get(FicOrderModel, purchase.order_id)
    model = FicPurchaseDetailModel
    rows = await db.scalars(select(model).where(model.purchase_key == key).order_by(model.line_key))
    items = [{
        "line_key": row.line_key, "sku_code": row.sku_code, "quantity": _amount(row.quantity),
        "booked_amount": _amount(row.booked_amount), "tracking_no": row.tracking_no,
        "logistics_company": row.logistics_company,
    } for row in rows]
    refund = FicPurchaseRefundModel
    refunds = await db.scalars(select(refund).where(refund.purchase_key == key).order_by(refund.status_updated_at.desc()))
    return SuccessResponse(data={
        "aftersales_issue": purchase.aftersales_issue,
        "aftersales_message": (purchase.aftersales or {}).get("message"),
        "resolutions": (purchase.aftersales or {}).get("resolutions", []),
        "cases": [{"source_id": sid, "refund_no": case.get("refund_no"), "status": case["status"],
                   "gap": None if "gap" not in case else f"{case['gap'] / 100:.2f}"}
                  for sid, case in (purchase.aftersales or {}).get("cases", {}).items()],
        "items": items, "sales_aftersales": await purchase_aftersales(db, purchase, sale),
        "km_external_code": purchase.km_external_code, "source_platform_order_no": purchase.source_platform_order_no,
        "refund_sync_issue": purchase.refund_sync_issue,
        "purchase_refunds": [_refund_detail(row) for row in refunds],
    })


class MobileRequest(BaseModel):
    sid: str = Field(min_length=1, max_length=64)
    purchase_key: str | None = Field(default=None, min_length=1, max_length=72)
    action: Literal["view", "copy"]


async def receiver_mobile(
    data: MobileRequest, auth: ReadOrders, db: Db,
    permission: Annotated[AuthSchema, Security(AuthPermission(["module_order:mobile"]))],
):
    value = await reveal(db, auth.user.id, data.sid, data.purchase_key, data.action)
    response = SuccessResponse(data=value)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return response


# 通用操作日志会保存 JSON 响应。此接口只写不含号码的专用审计表。
router.add_api_route("/receiver-mobile", receiver_mobile, methods=["POST"],
                     summary="查看或复制收件手机号", route_class_override=APIRoute)
