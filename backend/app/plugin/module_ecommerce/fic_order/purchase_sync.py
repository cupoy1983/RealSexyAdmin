"""只读取销售订单明确关联的采购记录，缺少可靠交易号时不猜测。"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from app.core.exceptions import CustomException
from app.utils.crypto_util import CryptoUtil
from app.plugin.infra.integration import ali1688_orders
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_order.model import PurchaseAttemptModel

from .mobile import link_mobile
from .model import FicOrderDetailModel, FicOrderModel, FicPurchaseDetailModel, FicPurchaseOrderModel, FicPurchaseRefundModel, FicRefundModel
from .purchase_lookup import read_linked_purchase
from .query import _self_fulfilled, self_store
from .sync import _identifier, _money, _text

PURCHASE_PRICE_INCREASE_PREFIX = "采购商品涨价，"
SHIPPED_SALE_STATES = ("SELLER_SEND_GOODS", "FINISHED")
SHIPPED_BUYER_STATES = ("waitbuyerreceive", "confirm_goods", "success")
CLOSED_BUYER_STATES = ("cancel", "closed", "terminated")


def _cents(value):
    money = _money(value)
    return money / 100 if money is not None else None


def _buyer_time(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y%m%d%H%M%S%f%z").astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


def payment_breakdown(result):
    """用已支付阶段核对明细实付与运费，不能仅凭应付金额推定付款。"""
    terms, products = result.get("tradeTerms"), result.get("productItems")
    if not isinstance(terms, list) or not terms or not isinstance(products, list) or not products:
        return None
    if any(str(term.get("payStatus")) not in {"2", "6"} for term in terms):
        return None
    payments = [_money(term.get("phasAmount")) for term in terms]
    items = [_money(item.get("itemAmount")) for item in products]
    shipping = _money(result["baseInfo"].get("shippingFee"))
    if any(x is None or x < 0 or x * 100 != int(x * 100) for x in [*payments, *items, shipping]):
        return None
    total = sum(payments)
    if total > 0 and sum(items) + shipping == total:
        return sum(items), shipping, total
    return None


def receiver_mobile(result):
    """仅取收件手机号，不使用买家账号联系方式。"""
    logistics = result.get("nativeLogistics")
    receiver = (result.get("baseInfo") or {}).get("receiverInfo")
    values = set()
    for source, field in ((logistics, "mobile"), (receiver, "toMobile")):
        if isinstance(source, dict):
            value = str(source.get(field) or "").strip()
            if re.fullmatch(r"1[3-9][0-9]{9}", value):
                values.add(value)
    if len(values) > 1:
        raise CustomException(msg="1688 收件手机号字段不一致，请人工核对")
    return next(iter(values), None)


def apply_buyer_view(row, expected, response, *, now=None):
    result = response.get("result") or {}
    base = result.get("baseInfo") or {}
    if (response.get("success") not in (True, "true") or _identifier(base.get("idOfStr") or base.get("id")) != expected
            or base.get("sellerOrder") is not False or not base.get("buyerLoginId")):
        raise CustomException(msg="1688 采购交易回查未确认买家和订单身份")
    if not row.receiver_mobile_encrypted:
        mobile = receiver_mobile(result)
        if mobile:
            row.receiver_mobile_encrypted = CryptoUtil.encrypt(mobile)
            row.receiver_mobile_source = "1688"
    row.trade_status = _text(base.get("status"))
    if row.cancel_state and row.trade_status in {"cancel", "terminated", "closed"}:
        actor = base.get("closeOperateType")
        verified = base.get("closeReason") == "buyerCancel" and actor in (None, "", "CLOSE_TRADE_BY_BUYER")
        if row.cancel_state != "confirmed":
            row.cancel_state = "confirmed" if verified else "closed_other"
    paid_at = _buyer_time(base.get("payTime")) or _buyer_time(base.get("payTimeStr"))
    row.payable_amount = _money(base.get("totalAmount"))
    row.payable_shipping = _money(base.get("shippingFee"))
    if row.trade_status == "waitbuyerpay" and paid_at is None and row.paid_at is None:
        created = _buyer_time(base.get("createTime"))
        row.unpaid_since_at = row.unpaid_since_at or (min(created, now) if created and now else now)
    # 1688 totalAmount 是应付。payTime 仅确认支付发生，实付字段保留给可核实的来源。
    if paid_at is not None:
        row.paid_at = paid_at
        amounts = payment_breakdown(result)
        if amounts:
            row.goods_paid, row.shipping_paid, row.total_paid = amounts
        issue = row.aftersales_issue or ""
        if issue.startswith(PURCHASE_PRICE_INCREASE_PREFIX):
            history = row.aftersales or {}
            note = "1688 已确认付款，自动解除涨价异常"
            item = {"actor": None, "time": (now or paid_at).replace(tzinfo=UTC).isoformat(),
                    "note": note, "issue": issue}
            row.aftersales = {**history, "resolutions": [*history.get("resolutions", []), item]}
            if history.get("message") in (None, issue):
                row.aftersales = {**row.aftersales, "message": note}
            row.aftersales_issue = None
            if row.aftersales_notice == issue:
                row.aftersales_notice = None


async def sync_buyer_refunds(db, purchase, response, now):
    trade = response["result"]
    base = trade["baseInfo"]
    source_rows = [base, *(trade.get("productItems") or [])]
    refund_ids = {str(item[key]) for item in source_rows for key in ("refundId", "refundIdForAs")
                  if item.get(key) not in (None, "", 0, "0")}
    known = {row.refund_no: row for row in await db.scalars(select(FicPurchaseRefundModel).where(
        FicPurchaseRefundModel.purchase_key == purchase.key,
    ))}
    for case in (purchase.aftersales or {}).get("cases", {}).values():
        if case.get("refund_no") and case["refund_no"] not in known:
            refund_ids.add(case["refund_no"])
    pending = {refund_no for refund_no, row in known.items() if row.platform_status not in {"refundsuccess", "refundclose"}}
    evidence = {}
    for refund_no in sorted(refund_ids | pending):
        answer = await ali1688_orders.refund_detail(refund_no)
        if answer.get("errorCode"):
            raise CustomException(msg="1688 采购退款详情暂不可用")
        detail = answer.get("result") or {}
        raw = detail.get("opOrderRefundModelDetail") or {}
        await _store_refund(db, purchase, raw, now, refund_no)
        # 只留逐行核验所需的字段，不保存买家详情原文。未提供数量时不能按整单结案。
        counts = raw.get("orderEntryCountMap")
        if (isinstance(counts, dict) and isinstance(raw.get("orderEntryIdList"), list)
                and all(_identifier(x) for x in raw["orderEntryIdList"])
                and all(_cents(raw.get(k)) is not None for k in ("applyPayment", "applyCarriage"))
                and (str(raw.get("status")).lower() != "refundsuccess"
                     or all(_cents(raw.get(k)) is not None for k in ("refundPayment", "refundCarriage")))):
            evidence[refund_no] = {str(k): str(v) for k, v in counts.items()}
    no_refund = {"", "no_refund", "norefund"}
    unknown = any(case.get("status") == "reserved" for case in (purchase.aftersales or {}).get("cases", {}).values())
    if not refund_ids and (unknown or any(str(item.get("refundStatus") or "").lower() not in no_refund for item in source_rows)):
        found = False
        for completed in (False, True):
            answer = await ali1688_orders.active_or_completed_refunds(purchase.buyer_order_no, completed=completed)
            rows = (answer.get("result") or {}).get("opOrderRefundModels")
            if answer.get("errorCode") or not isinstance(rows, list):
                raise CustomException(msg="1688 未确认返回退款记录")
            for raw in rows:
                await _store_refund(db, purchase, raw, now, _identifier(raw.get("refundId")))
                found = True
        if not found:
            raise CustomException(msg="1688 有退款状态，未取得对应退款单")
    if (any(str(item.get("refundStatusForAs") or "").lower() not in no_refund for item in source_rows)
            and not any(item.get("refundIdForAs") not in (None, "", "0", 0) for item in source_rows)):
        raise CustomException(msg="1688 售后退款单号暂不可用")
    data = purchase.aftersales or {}
    if not data.get("cases") and (refund_ids or known or data.get("external_check")):
        keys = ("productID", "specId", "quantity", "quantityFactor", "subItemIDString", "subItemID",
                "itemAmount", "status", "refundId", "refundIdForAs", "refundStatus", "refundStatusForAs")
        products = [{k: str(item[k]) for k in keys if item.get(k) is not None}
                    for item in trade.get("productItems") or []]
        purchase.aftersales = {**data, "external_check": {"counts": evidence, "products": products}}


async def _store_refund(db, purchase, raw, now, refund_no):
    status = _text(raw.get("status"))
    if (not refund_no or len(refund_no) > 72 or refund_no != _identifier(raw.get("refundId"))
            or _identifier(raw.get("orderId")) != purchase.buyer_order_no or not status or len(status) > 64):
        raise CustomException(msg="1688 退款和采购交易归属未确认")
    row = await db.get(FicPurchaseRefundModel, refund_no)
    updated = _buyer_time(raw.get("gmtModified"))
    if row is None:
        row = FicPurchaseRefundModel(refund_no=refund_no, purchase_key=purchase.key)
        db.add(row)
    elif row.purchase_key != purchase.key:
        raise CustomException(msg="该 1688 退款已关联其他采购交易")
    elif updated and row.status_updated_at and updated < row.status_updated_at:
        return
    if row.platform_status in {"refundsuccess", "refundclose"} and status.lower() != row.platform_status:
        raise CustomException(msg="采购退款终态与回查不一致")
    # 旧记录可能带有待审核阶段的预填金额，不能沿用到首次成功回执。
    if status.lower() == "refundsuccess" and row.platform_status != "refundsuccess":
        row.refunded_amount = row.refunded_shipping = None
    row.platform_status = status.lower()
    entries = raw.get("orderEntryIdList")
    if isinstance(entries, list):
        row.entry_ids = [_identifier(value) for value in entries if _identifier(value)]
    elif row.entry_ids is None:
        row.entry_ids = []
    for field, source in (("applied_amount", "applyPayment"), ("applied_shipping", "applyCarriage")):
        amount = _cents(raw.get(source))
        if amount is not None:
            setattr(row, field, amount)
    payment, carriage = _cents(raw.get("refundPayment")), _cents(raw.get("refundCarriage"))
    # 1688 在待卖家同意时可能原样回填申请货款和运费，这时尚未到账。
    if (row.platform_status == "waitselleragree" and payment is not None and carriage is not None
            and payment == row.applied_amount and carriage == row.applied_shipping):
        row.refunded_amount = row.refunded_shipping = None
    else:
        if payment is not None:
            row.refunded_amount = payment
        if carriage is not None:
            row.refunded_shipping = carriage
    row.status_updated_at, row.synced_at = updated or row.status_updated_at, now
    await db.flush()


def _self_shop():
    return select(StoreModel.id).where(
        StoreModel.kuaimai_shop_id == FicOrderModel.shop_id,
        self_store(),
        StoreModel.is_deleted.is_(False),
    ).correlate(FicOrderModel).exists()


async def _replace_details(db, purchase, details, sale_lines):
    # 快麦详情未提供可靠明细主键。同规格同物流归并数量和金额，以稳定业务组为键。
    groups = {}
    for line in details:
        item, sku = _identifier(line.get("sysItemId")), _identifier(line.get("sysSkuId"))
        code, tracking = _text(line.get("outerId")), _text(line.get("outSid"))
        key = (item, sku, code, tracking)
        quantity = _money(line.get("count"))
        if quantity is None or quantity < 0 or not any((item, sku, code)):
            raise CustomException(msg="快麦采购明细缺少规格或数量")
        amount = _cents(line.get("amount"))
        group = groups.setdefault(key, [Decimal(0), Decimal(0), _text(line.get("templateName"))])
        group[0] += quantity
        group[1] = group[1] + amount if group[1] is not None and amount is not None else None
    existing = {row.line_key: row for row in await db.scalars(
        select(FicPurchaseDetailModel).where(FicPurchaseDetailModel.purchase_key == purchase.key)
    )}
    for key, (quantity, amount, company) in groups.items():
        item, sku, code, tracking = key
        line_key = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
        row = existing.pop(line_key, None)
        if row is None:
            row = FicPurchaseDetailModel(purchase_key=purchase.key, line_key=line_key)
            db.add(row)
        matches = [
            line.id for line in sale_lines if
            ((line.erp_item_id, line.erp_sku_id) == (item, sku) if item and sku else code and line.sku_code == code)
        ]
        row.sale_detail_id = matches[0] if len(matches) == 1 else None
        row.sku_code, row.quantity, row.booked_amount = code, quantity, amount
        row.tracking_no, row.logistics_company = tracking, company
    for row in existing.values():
        await db.delete(row)


async def sync_buyer_purchase(order, row, attempt, now):
    # 只查询本地已核对的交易号。
    buyer_id = attempt.platform_order_id
    response = await ali1688_orders.detail(buyer_id)
    expected = (attempt.snapshot or {}).get("buyer_login")
    if (expected or (attempt.snapshot or {}).get("km_purchase_id")) and (
        not expected or (response.get("result") or {}).get("baseInfo", {}).get("buyerLoginId") != expected
    ):
        raise CustomException(msg="关联交易买家身份变化")
    apply_buyer_view(row, buyer_id, response, now=now)
    link_mobile(order, row)
    row.method, row.synced_at = attempt.method, now
    return response


async def sync_purchases_for_order(db, order_id, now, *, shipment=False):
    order = await db.get(FicOrderModel, order_id, with_for_update=True)
    if order is None:
        raise CustomException(msg="销售主订单不存在")
    eligible = ~_self_fulfilled(db.get_bind().dialect.name == "mysql")
    lines = list(await db.scalars(select(FicOrderDetailModel).join(FicOrderModel).where(
        FicOrderDetailModel.order_id == order_id, _self_shop(), eligible,
    )))
    codes = sorted({line.km_purchase_code for line in lines if line.km_purchase_code})
    client = KuaimaiClient(None)
    shipped_rows = []
    for code in codes:
        owner = await db.scalar(select(FicOrderDetailModel.order_id).where(
            FicOrderDetailModel.km_purchase_code == code, FicOrderDetailModel.order_id != order_id,
        ).limit(1))
        if owner is not None:
            raise CustomException(msg="同一快麦采购单关联多个销售主单，须人工核对")
        raw, details, km_id = await read_linked_purchase(client, code)
        key = "km:" + km_id
        row = await db.get(FicPurchaseOrderModel, key)
        if row and row.order_id != order_id:
            raise CustomException(msg="快麦采购单已关联其他销售订单")
        if row is None:
            row = FicPurchaseOrderModel(key=key, order_id=order_id, synced_at=now)
            db.add(row)
        row.km_purchase_code, row.km_purchase_id = code, km_id
        external, source = _identifier(raw.get("sourceId")), _identifier(raw.get("sourceOrderId"))
        if "sourceId" in raw and (external is None or len(external) <= 128):
            row.km_external_code = external
        if "sourceOrderId" in raw and (source is None or len(source) <= 128):
            row.source_platform_order_no = source
        row.erp_status, row.booked_amount = _text(raw.get("status")), _cents(raw.get("totalAmount"))
        row.synced_at = now
        await db.flush()
        await _replace_details(db, row, details, [line for line in lines if line.km_purchase_code == code])
        if shipment and all(_text(line.get("outSid")) and _text(line.get("templateName")) for line in details):
            shipped_rows.append(row)
    attempts = list(await db.scalars(select(PurchaseAttemptModel).where(
        PurchaseAttemptModel.sid == order.sid, PurchaseAttemptModel.platform_order_id.is_not(None),
        PurchaseAttemptModel.state == "purchased",
    )))
    for attempt in attempts:
        # 每次仅查询本地已核对的采购交易。
        buyer_id = attempt.platform_order_id
        row = await db.scalar(select(FicPurchaseOrderModel).where(FicPurchaseOrderModel.buyer_order_no == buyer_id))
        if row and row.order_id != order_id:
            raise CustomException(msg="1688 采购交易已关联其他销售订单")
        if row is None:
            row = FicPurchaseOrderModel(key="ali:" + buyer_id, order_id=order_id, buyer_order_no=buyer_id, synced_at=now)
            db.add(row)
        response = await sync_buyer_purchase(order, row, attempt, now)
        if shipment:
            continue
        try:
            async with db.begin_nested():
                await sync_buyer_refunds(db, row, response, now)
        except (CustomException, ValueError, TypeError, AttributeError):
            row.refund_sync_issue = True
        else:
            row.refund_sync_issue = False
    for row in shipped_rows:
        if not row.buyer_order_no or row.trade_status in (*SHIPPED_BUYER_STATES, *CLOSED_BUYER_STATES):
            row.aftersales = {**(row.aftersales or {}), "sales_shipment_tracking": order.tracking_no or ""}
    if not shipment:
        order.purchase_checked_at = now
    await db.flush()
    return {"kuaimai": len(codes), "buyer": len(attempts)}


async def due_shipment_orders(db, *, after=0, limit=20):
    sale, detail, purchase = FicOrderModel, FicOrderDetailModel, aliased(FicPurchaseOrderModel)
    current = select(purchase.key).where(
        purchase.order_id == sale.id, purchase.km_purchase_code == detail.km_purchase_code,
        or_(purchase.aftersales["sales_shipment_tracking"].as_string() == func.coalesce(sale.tracking_no, ""),
            purchase.trade_status.in_(CLOSED_BUYER_STATES)),
    ).correlate(sale, detail).exists()
    pending_shipment = select(detail.id).where(
        detail.order_id == sale.id, detail.km_purchase_code.is_not(None), ~current,
        ~_self_fulfilled(db.get_bind().dialect.name == "mysql"),
    ).correlate(sale).exists()
    return list(await db.scalars(select(sale.id).where(
        sale.id > after, sale.is_cancelled.is_not(True), _self_shop(),
        or_(sale.erp_status.in_(SHIPPED_SALE_STATES),
            sale.platform_status.in_(("SELLER_SEND_GOODS", "WAIT_BUYER_CONFIRM_GOODS", "waitbuyerreceive"))),
        pending_shipment,
    ).order_by(sale.id).limit(limit)))


async def due_unpaid_purchases(db, now, age, *, after="", limit=20):
    sale, purchase, attempt = FicOrderModel, FicPurchaseOrderModel, PurchaseAttemptModel
    return (await db.execute(select(purchase.key, purchase.order_id).join(
        sale, sale.id == purchase.order_id,
    ).join(attempt, (attempt.active_sid == sale.sid) & (attempt.platform_order_id == purchase.buyer_order_no)).where(
        attempt.state == "purchased",
        purchase.key > after, purchase.trade_status == "waitbuyerpay", purchase.paid_at.is_(None),
        purchase.synced_at <= now - age,
    ).order_by(purchase.key).limit(limit))).all()


async def sync_purchase_payment(db, key, order_id, now, age):
    sale = await db.get(FicOrderModel, order_id, with_for_update=True)
    row = await db.get(FicPurchaseOrderModel, key, with_for_update=True, populate_existing=True)
    if (not sale or not row or row.order_id != sale.id or row.paid_at or row.trade_status != "waitbuyerpay"
            or row.synced_at > now - age):
        return
    attempt = await db.scalar(select(PurchaseAttemptModel).where(
        PurchaseAttemptModel.active_sid == sale.sid, PurchaseAttemptModel.state == "purchased",
        PurchaseAttemptModel.platform_order_id == row.buyer_order_no,
    ))
    if attempt and row.buyer_order_no:
        await sync_buyer_purchase(sale, row, attempt, now)
        return row, attempt


async def due_purchase_orders(db, now, limit=20, *, night=False, age=None):
    age = age or (timedelta(hours=1) if night else timedelta(minutes=10))
    sale, purchase, refund = FicOrderModel, FicPurchaseOrderModel, FicPurchaseRefundModel
    confirmed = select(PurchaseAttemptModel.id).where(
        PurchaseAttemptModel.active_sid == sale.sid, PurchaseAttemptModel.state == "purchased",
        PurchaseAttemptModel.platform_order_id.is_not(None),
    ).exists()
    sales_ticket = select(FicRefundModel.source_id).where(
        FicRefundModel.order_id == sale.id, FicRefundModel.workorder_status.in_(("2", "12")),
    ).exists()
    purchase_refund = select(refund.refund_no).where(
        refund.purchase_key == purchase.key, refund.platform_status.not_in(("refundsuccess", "refundclose")),
    ).correlate(purchase).exists()
    has_purchase_refund = select(refund.refund_no).where(
        refund.purchase_key == purchase.key,
    ).correlate(purchase).exists()
    purchase_aftersale = select(purchase.key).where(purchase.order_id == sale.id, or_(
        purchase.refund_sync_issue.is_(True), purchase_refund,
        (func.coalesce(purchase.aftersales["cases"].as_string(), "").not_in(("", "{}"))) & ~has_purchase_refund,
        purchase.cancel_state.in_(("reserved", "submitted", "needs_review", "closed_other")),
        (sale.refund_status == "HAS_REFUNDED") & func.coalesce(purchase.trade_status, "").not_in(CLOSED_BUYER_STATES),
    )).correlate(sale).exists()
    return list(await db.scalars(select(sale.id).where(
        confirmed,
        or_(sale.refund_status == "IN_PROGRESS", sales_ticket, purchase_aftersale),
        or_(sale.purchase_checked_at.is_(None), sale.purchase_checked_at <= now - age),
    ).order_by(sale.purchase_checked_at, sale.id).limit(limit)))
