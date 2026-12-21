"""订单处理页的只读查询。筛选和记录数都基于销售主单。"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import String, and_, case, cast, func, literal, or_, select
from sqlalchemy.orm import aliased

from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, StoreModel, TagModel
from app.plugin.module_order.model import PurchaseAttemptModel, SourceOrderModel
from app.plugin.module_order.service import PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED, can_recheck_automatically
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SkuDeliveryModel

from .model import FicOrderDetailModel as Detail
from .mobile import summary as mobile_summary
from .model import FicOrderModel as Order
from .model import FicPurchaseOrderModel as LinkedPurchase
from .model import FicPurchaseDetailModel, FicPurchaseRefundModel, FicRefundDetailModel
from .model import FicRefundModel as Refund

CHINA = ZoneInfo("Asia/Shanghai")
TERMINAL = ("CLOSED", "TRADE_CLOSED", "FINISHED", "CANCEL", "SELLER_SEND_GOODS", "SELLER_CONSIGNED_PART")


def self_store():
    return StoreModel.tags.any(and_(
        TagModel.business_type == BUSINESS_TYPE_SELF, TagModel.is_system.is_(False), TagModel.is_deleted.is_(False),
    ))


class OrderFilters(BaseModel):
    page_no: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    tab: Literal["all", "dropship", "exception"] = "all"
    shop_id: str | None = Field(default=None, max_length=64)
    platform: str | None = Field(default=None, max_length=64)
    order_no: str | None = Field(default=None, max_length=128)
    product: str | None = Field(default=None, max_length=128)
    paid_from: date | None = None
    paid_to: date | None = None
    shipped_from: date | None = None
    shipped_to: date | None = None
    trade_status: str | None = Field(default=None, max_length=64)
    refund_status: str | None = Field(default=None, max_length=64)
    fulfillment: Literal["self", "dropship", "mixed"] | None = None
    purchase_status: str | None = Field(default=None, max_length=32)
    purchase_method: Literal["system", "manual"] | None = None
    purchase_no: str | None = Field(default=None, max_length=128)
    tracking_no: str | None = Field(default=None, max_length=128)
    exception_type: Literal["mixed", "paused", "reconciling", "source_changed", "purchase_issue", "audit_issue"] | None = None

    @model_validator(mode="after")
    def check_ranges(self):
        if any(a and b and a > b for a, b in (
            (self.paid_from, self.paid_to), (self.shipped_from, self.shipped_to)
        )):
            raise ValueError("开始日期不能晚于结束日期")
        return self


def _instant(value):
    return value.replace(tzinfo=UTC).isoformat() if value else None


def _amount(value):
    return format(value, "f") if value is not None else None


def _day_start(value):
    return datetime.combine(value, time.min, CHINA).astimezone(UTC).replace(tzinfo=None)


def _self_fulfilled(mysql):
    full_id = and_(Detail.erp_item_id.is_not(None), Detail.erp_sku_id.is_not(None))
    identified = literal("km:") + Detail.erp_item_id + literal(":") + Detail.erp_sku_id
    if mysql:
        identified = identified.collate("utf8mb4_unicode_ci")
    by_identity = select(SkuDeliveryModel.sku_key).where(
        SkuDeliveryModel.sku_key == identified, SkuDeliveryModel.delivery_mode == "self",
    ).correlate(Detail).exists()

    # 缺 ERP 规格 ID 时，只接受能唯一定位到快麦档案的商家规格编码。
    matching_skus = select(func.count()).select_from(ItemSkuModel).join(ItemModel).where(
        ItemSkuModel.sku_outer_id == Detail.sku_code, ItemModel.is_deleted.is_(False),
    ).correlate(Detail).scalar_subquery()
    suffix = func.coalesce(cast(ItemSkuModel.sys_sku_id, String), literal("code:") + ItemSkuModel.sku_outer_id)
    setting_key = literal("km:") + cast(ItemModel.sys_item_id, String) + literal(":") + suffix
    if mysql:
        setting_key = setting_key.collate("utf8mb4_unicode_ci")
    by_code = select(ItemSkuModel.id).join(ItemModel).join(
        SkuDeliveryModel, SkuDeliveryModel.sku_key == setting_key,
    ).where(
        ItemSkuModel.sku_outer_id == Detail.sku_code, ItemModel.is_deleted.is_(False),
        SkuDeliveryModel.delivery_mode == "self",
    ).correlate(Detail).exists()
    return or_(and_(full_id, by_identity), and_(~full_id, matching_skus == 1, by_code))


def _detail_exists(*conditions):
    return select(Detail.id).where(Detail.order_id == Order.id, *conditions).correlate(Order).exists()


def _list_columns(mysql, refund_settled):
    self_mode = _self_fulfilled(mysql)
    has_self, has_drop = _detail_exists(self_mode), _detail_exists(~self_mode)
    mode = case((and_(has_self, has_drop), "mixed"), (has_drop, "dropship"), (has_self, "self"))
    ongoing = and_(
        Order.is_cancelled.is_not(True),
        func.coalesce(Order.erp_status, "").not_in(TERMINAL),
        func.coalesce(Order.platform_status, "").not_in(TERMINAL),
    )
    purchase_issue = select(LinkedPurchase.key).where(
        LinkedPurchase.order_id == Order.id, or_(LinkedPurchase.mobile_conflict.is_(True), LinkedPurchase.aftersales_issue.is_not(None),
                                                LinkedPurchase.refund_sync_issue.is_(True)),
    ).correlate(Order).exists()
    exception = case(
        (purchase_issue, "purchase_issue"),
        (SourceOrderModel.audit_result["state"].as_string().in_(("blocked", "rejected", "unknown", "changed")), "audit_issue"),
        (and_(SourceOrderModel.state == "reconciling", func.coalesce(PurchaseAttemptModel.state, "").not_in(
            ("draft_pending", "draft_ready", "ali_sending", "ali_pending"))), "reconciling"),
        (SourceOrderModel.state == "paused", "paused"),
        (and_(SourceOrderModel.state == "purchased", or_(
            SourceOrderModel.reason == PURCHASE_SOURCE_CHANGED,
            and_(SourceOrderModel.reason == PURCHASE_SALES_REFUND, ~refund_settled),
        )), "source_changed"),
        (and_(mode == "mixed", ongoing, func.coalesce(SourceOrderModel.state, "").not_in(("purchased", "excluded"))), "mixed"),
    )
    return has_drop, mode, exception


def _refund_totals(order_ids):
    # 同一平台退款号只计最新工单，避免多份工单重复累计一笔退款。
    ranked = select(
        Refund.order_id, Refund.platform_refund_amount, Refund.workorder_status,
        func.row_number().over(
            partition_by=(Refund.order_id, func.coalesce(Refund.platform_refund_id, Refund.source_id)),
            order_by=(Refund.source_updated_at.desc(), Refund.source_id.desc()),
        ).label("rank"),
    ).where(Refund.order_id.in_(order_ids)).subquery()
    return select(ranked.c.order_id, func.sum(ranked.c.platform_refund_amount)).where(
        ranked.c.rank == 1, func.coalesce(ranked.c.workorder_status, "").not_in(("10", "11")),
    ).group_by(ranked.c.order_id)


def _refund_settled(superseded):
    """仅退款的资金结案独立于快麦工单办理进度。多笔售后不推断全退。"""
    latest = select(Refund.source_id).where(
        Refund.order_id == Order.id, ~superseded, func.coalesce(Refund.workorder_status, "") != "10",
    ).correlate(Order)
    sale = latest.where(
        Refund.aftersale_type.in_(("1", "5")), Refund.workorder_status.in_(("2", "9", "12")),
        Refund.platform_refund_amount == Order.paid_amount,
    )
    refund = FicPurchaseRefundModel
    purchases = select(LinkedPurchase.key).where(LinkedPurchase.order_id == Order.id).correlate(Order)
    paid_back = purchases.join(refund, refund.purchase_key == LinkedPurchase.key).where(
        LinkedPurchase.buyer_order_no.is_not(None),
        LinkedPurchase.trade_status.in_(("cancel", "closed", "terminated")),
        LinkedPurchase.payable_amount > 0, refund.platform_status == "refundsuccess",
        refund.refunded_shipping == LinkedPurchase.payable_shipping,
        refund.refunded_amount + refund.refunded_shipping == LinkedPurchase.payable_amount,
    )
    return and_(
        Order.erp_status == "CLOSED", Order.refund_status == "HAS_REFUNDED", Order.paid_amount > 0,
        latest.with_only_columns(func.count(Refund.source_id)).scalar_subquery() == 1, sale.exists(),
        purchases.with_only_columns(func.count(LinkedPurchase.key)).scalar_subquery() == 1,
        paid_back.exists(),
    )


def _purchase_state(mode, exception, superseded, refund_settled):
    verified = select(LinkedPurchase.key).where(
        LinkedPurchase.order_id == Order.id, LinkedPurchase.buyer_order_no.is_not(None),
    ).correlate(Order)
    purchase_refund = select(FicPurchaseRefundModel.refund_no).join(
        LinkedPurchase, LinkedPurchase.key == FicPurchaseRefundModel.purchase_key,
    ).where(LinkedPurchase.order_id == Order.id,
            FicPurchaseRefundModel.platform_status.not_in(("refundsuccess", "refundclose"))).correlate(Order).exists()
    sale_refund = select(Refund.source_id).where(
        Refund.order_id == Order.id, func.coalesce(Refund.workorder_status, "").not_in(("9", "10", "11")), ~superseded,
    ).correlate(Order).exists()
    in_aftersales = or_(Order.refund_status == "IN_PROGRESS", sale_refund, purchase_refund)
    unsettled = verified.where(or_(
        func.coalesce(LinkedPurchase.trade_status, "").not_in(("success", "cancel", "closed", "terminated")),
        LinkedPurchase.refund_sync_issue.is_(True),
        LinkedPurchase.cancel_state.in_(("reserved", "submitted", "needs_review", "closed_other")),
    )).exists()
    closed_sale = or_(Order.erp_status == "FINISHED", Order.platform_status == "TRADE_FINISHED")
    completed = and_(mode == "dropship", closed_sale, Order.is_cancelled.is_not(True), exception.is_(None),
                     ~func.coalesce(in_aftersales, False), ~unsettled,
                     verified.where(LinkedPurchase.trade_status == "success").exists())
    return case(
        (and_(mode == "dropship", exception.is_(None), ~unsettled, ~purchase_refund,
              refund_settled), "refund_settled"),
        (and_(verified.exists(), in_aftersales), "aftersales"), (completed, "completed"),
        else_=func.coalesce(PurchaseAttemptModel.state, SourceOrderModel.state),
    )


async def order_page(db, filters):
    newer = aliased(Refund)
    superseded = select(newer.source_id).where(
        newer.order_id == Refund.order_id,
        func.coalesce(newer.platform_refund_id, newer.source_id) == func.coalesce(Refund.platform_refund_id, Refund.source_id),
        or_(newer.source_updated_at > Refund.source_updated_at,
            and_(newer.source_updated_at == Refund.source_updated_at, newer.source_id > Refund.source_id)),
    ).correlate(Refund).exists()
    refund_settled = _refund_settled(superseded)
    has_drop, mode, exception = _list_columns(db.get_bind().dialect.name == "mysql", refund_settled)
    purchase_state = _purchase_state(mode, exception, superseded, refund_settled)
    query = select(Order, StoreModel.store_name, StoreModel.platform, SourceOrderModel, PurchaseAttemptModel,
                   mode.label("fulfillment"), exception.label("exception_type"), purchase_state.label("purchase_state")).outerjoin(
        StoreModel, and_(StoreModel.kuaimai_shop_id == Order.shop_id, StoreModel.is_deleted.is_(False)),
    ).outerjoin(SourceOrderModel, SourceOrderModel.sid == Order.sid).outerjoin(
        PurchaseAttemptModel, PurchaseAttemptModel.active_sid == Order.sid,
    )
    if filters.tab == "dropship":
        query = query.where(has_drop)
    elif filters.tab == "exception":
        query = query.where(exception.is_not(None))
    for field, value in (
        (Order.shop_id, filters.shop_id), (Order.platform, filters.platform),
        (mode, filters.fulfillment), (exception, filters.exception_type),
        (PurchaseAttemptModel.method, filters.purchase_method), (Order.tracking_no, filters.tracking_no),
    ):
        if value:
            query = query.where(field == value)
    if filters.order_no:
        value = filters.order_no.strip()
        query = query.where(or_(Order.sid == value, Order.platform_order_no == value, _detail_exists(
            or_(Detail.platform_order_no == value, Detail.platform_detail_no == value))))
    if filters.product:
        value = filters.product.strip()
        query = query.where(_detail_exists(or_(
            Detail.product_code.contains(value, autoescape=True), Detail.sku_code.contains(value, autoescape=True),
            Detail.product_snapshot["title"].as_string().contains(value, autoescape=True),
            Detail.product_snapshot["platform_title"].as_string().contains(value, autoescape=True),
        )))
    if filters.trade_status:
        query = query.where(or_(Order.erp_status == filters.trade_status, Order.platform_status == filters.trade_status))
    if filters.refund_status:
        value = filters.refund_status
        query = query.where(or_(
            Order.refund_status == value, _detail_exists(Detail.refund_status == value),
            select(Refund.source_id).where(Refund.order_id == Order.id, Refund.platform_status == value).exists(),
        ))
    if filters.purchase_status:
        query = query.where(purchase_state == filters.purchase_status)
    if filters.purchase_no:
        linked = select(LinkedPurchase.key).where(
            LinkedPurchase.order_id == Order.id,
            or_(
                LinkedPurchase.km_purchase_code == filters.purchase_no,
                LinkedPurchase.km_external_code == filters.purchase_no,
                LinkedPurchase.buyer_order_no == filters.purchase_no,
            ),
        ).correlate(Order).exists()
        query = query.where(or_(PurchaseAttemptModel.platform_order_id == filters.purchase_no, linked))
    for field, start, end in (
        (Order.paid_at, filters.paid_from, filters.paid_to), (Order.shipped_at, filters.shipped_from, filters.shipped_to),
    ):
        if start:
            query = query.where(field >= _day_start(start))
        if end:
            query = query.where(field < _day_start(end) + timedelta(days=1))
    total = await db.scalar(select(func.count()).select_from(query.with_only_columns(Order.id).subquery()))
    rows = (await db.execute(query.order_by(Order.synced_at.desc(), Order.id.desc())
                            .offset((filters.page_no - 1) * filters.page_size).limit(filters.page_size))).all()
    totals = dict((await db.execute(_refund_totals([row[0].id for row in rows]))).all()) if rows else {}
    purchases = (await db.execute(select(
        LinkedPurchase.order_id, LinkedPurchase.buyer_order_no, LinkedPurchase.paid_at, LinkedPurchase.trade_status,
    ).where(
        LinkedPurchase.order_id.in_([row[0].id for row in rows]),
    ))).all() if rows else []
    linked_orders = {p.order_id for p in purchases}
    paid_orders = {p.order_id for p in purchases if p.buyer_order_no and p.paid_at}
    unpaid_orders = {p.order_id for p in purchases if p.buyer_order_no and p.trade_status == "waitbuyerpay"}
    return {"total": total, "items": [
        {
            **mobile_summary(order),
            "id": str(order.id), "sid": order.sid, "shop_id": order.shop_id, "shop_name": shop or order.shop_id,
            "platform": order.platform, "store_platform": store_platform, "platform_order_no": order.platform_order_no,
            "erp_status": order.erp_status, "platform_status": order.platform_status, "is_cancelled": order.is_cancelled,
            "refund_status": order.refund_status, "fulfillment": fulfillment,
            "paid_amount": _amount(order.paid_amount), "shipping_amount": _amount(order.shipping_amount),
            "refund_amount": _amount(order.refund_amount if order.refund_amount is not None else totals.get(order.id)),
            "currency": order.currency, "paid_at": _instant(order.paid_at), "shipped_at": _instant(order.shipped_at),
            "synced_at": _instant(order.synced_at), "tracking_no": order.tracking_no,
            "logistics_company": order.logistics_company,
            "region": " ".join(str(order.masked_shipping[key]) for key in (
                "receiverState", "receiverCity", "receiverDistrict",
            ) if order.masked_shipping and order.masked_shipping.get(key)),
            "exception_type": problem,
            "exception_reason": source.audit_result.get("reason") if problem == "audit_issue" else "采购异常，请查看关联采购" if problem == "purchase_issue" else "自发与代发混合，需先拆单" if problem == "mixed" else source.reason if problem and source else None,
            "purchase_state": state,
            "dropship_paid": order.id in paid_orders,
            "dropship_unpaid": order.id in unpaid_orders,
            "preflight_at": _instant(source.checked_at) if source and (source.validation or {}).get("mode") == "preflight" else None,
            "preflight_reason": (source.validation or {}).get("reason") if source and (source.validation or {}).get("mode") == "preflight" else None,
            "purchase_method": purchase.method if purchase else None,
            "buyer_order_no": purchase.platform_order_id if purchase else None,
            "audit_reason": (source.audit_result or {}).get("reason") if source else None,
            "has_source": source is not None,
            "notification_state": (source.notification or {}).get("state") if source and problem else None,
            "has_linked_purchase": order.id in linked_orders,
            "can_retry": bool(source and source.state == "paused" and (
                (not purchase and order.id not in linked_orders and not can_recheck_automatically(source)) or
                (purchase and purchase.method == "system" and purchase.state == "draft_ready"))),
        }
        for order, shop, store_platform, source, purchase, fulfillment, problem, state in rows
    ]}


async def order_lines(db, sid):
    linked_detail = select(FicPurchaseDetailModel.sale_detail_id).where(
        FicPurchaseDetailModel.purchase_key == LinkedPurchase.key, FicPurchaseDetailModel.sale_detail_id == Detail.id,
    ).correlate(LinkedPurchase, Detail).exists()
    paid = select(LinkedPurchase.key).where(
        LinkedPurchase.order_id == Detail.order_id, LinkedPurchase.buyer_order_no.is_not(None),
        LinkedPurchase.paid_at.is_not(None), or_(LinkedPurchase.km_purchase_code == Detail.km_purchase_code, linked_detail),
    ).correlate(Detail).exists()
    results = (await db.execute(select(Detail, _self_fulfilled(db.get_bind().dialect.name == "mysql"), paid).join(Order)
                                .where(Order.sid == sid).order_by(Detail.id))).all()
    refund_rows = (await db.execute(select(Refund, FicRefundDetailModel).join(Order, Order.id == Refund.order_id)
                                  .outerjoin(FicRefundDetailModel, FicRefundDetailModel.refund_id == Refund.source_id)
                                  .where(Order.sid == sid).order_by(Refund.source_updated_at.desc()))).all()
    return {
        "items": [{
            "id": str(line.id), "source_detail_id": line.source_detail_id,
            "platform_detail_no": line.platform_detail_no,
            "title": (line.product_snapshot or {}).get("title") or (line.product_snapshot or {}).get("platform_title"),
            "specification": (line.product_snapshot or {}).get("specification") or (line.product_snapshot or {}).get("platform_specification"),
            "product_code": line.product_code, "sku_code": line.sku_code, "quantity": line.quantity,
            "paid_amount": _amount(line.paid_amount), "erp_status": line.erp_status,
            "refund_status": line.refund_status, "fulfillment": "self" if is_self else "dropship",
            "dropship_paid": bool(dropship_paid),
        } for line, is_self, dropship_paid in results],
        "refunds": [{
            "source_id": row.source_id, "platform_refund_id": row.platform_refund_id,
            "line_id": item.source_line_id if item else None,
            "detail_id": str(item.order_detail_id) if item and item.order_detail_id is not None else None,
            "platform_status": row.platform_status, "workorder_status": row.workorder_status,
            "amount": _amount(item.platform_refund_amount if item else row.platform_refund_amount),
        } for row, item in refund_rows],
    }


async def filter_options(db):
    shops = (await db.execute(select(Order.shop_id, StoreModel.store_name).distinct()
                             .outerjoin(StoreModel, and_(StoreModel.kuaimai_shop_id == Order.shop_id,
                                                        StoreModel.is_deleted.is_(False)))
                             .order_by(StoreModel.store_name, Order.shop_id))).all()
    return {
        "shops": [{"value": shop, "label": name or shop} for shop, name in shops],
        "platforms": list(await db.scalars(select(Order.platform).where(Order.platform.is_not(None)).distinct().order_by(Order.platform))),
    }
