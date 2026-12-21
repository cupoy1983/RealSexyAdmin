"""将快麦在线订单的只读数据写入销售主子表。事务由来源同步管理。"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_order.memo import dropship_memo, message_text

from .mobile import sync_mobile
from .model import FicOrderDetailModel, FicOrderModel


def _text(value):
    if value is None:
        return None
    return str(value).strip() or None


def _identifier(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value in (0, "0"):
        return None
    return _text(value)


def _money(value):
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if amount.is_finite() and abs(amount) < Decimal("100000000000000"):
            return amount
    except (InvalidOperation, ValueError):
        pass
    raise CustomException(msg="快麦订单金额格式无效，本轮未更新")


def _time(value):
    if value in (None, "", 0, "0"):
        return None
    try:
        millis = int(value)
        # 快麦对未记录的履约时间使用 2000 年占位值。
        if millis in (0, 946656000000):
            return None
        return datetime.fromtimestamp(millis / 1000, UTC).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError, OSError):
        raise CustomException(msg="快麦订单时间字段无效，本轮未更新") from None


def _quantity(line):
    try:
        quantity = Decimal(str(line.get("num")))
        if quantity.is_finite() and 0 <= quantity <= 2147483647 and quantity == quantity.to_integral_value():
            return int(quantity)
    except InvalidOperation:
        pass
    raise CustomException(msg="快麦子订单数量格式无效，本轮未更新")


def _rows(raw):
    groups = [raw.get("orders"), raw.get("closeOrders")]
    lines = {}
    for group in groups:
        if group is None:
            continue
        if not isinstance(group, list):
            raise CustomException(msg="快麦子订单列表格式无效，本轮未更新")
        seen = set()
        for line in group:
            key = _identifier(line.get("id")) if isinstance(line, dict) else None
            if not key or len(key) > 64 or key in seen:
                raise CustomException(msg="快麦子订单标识缺失或重复，本轮未更新")
            seen.add(key)
            # 当前明细优先。关闭明细可能在两处同时出现。
            lines.setdefault(key, line)
    return lines


def _snapshot(line):
    return {
        "title": line.get("title"),
        "platform_title": line.get("platFormTitle"),
        "specification": line.get("propertiesName"),
        "platform_specification": line.get("platSkuPropertiesName"),
        "image": line.get("picPath") or line.get("sysPicPath"),
        "product_code": line.get("mainOuterId"),
        "sku_code": line.get("sysOuterId") or line.get("outerId"),
    }


async def sync_sales_order(db, raw, synced_at, *, cancelled=False):
    sid = _identifier(raw.get("sid"))
    shop_id = _identifier(raw.get("userId"))
    if not sid or len(sid) > 64 or not shop_id or len(shop_id) > 64:
        raise CustomException(msg="快麦订单缺少有效主单或店铺标识，本轮未更新")
    incoming = _rows(raw)
    source_updated_at = _time(raw.get("updTime"))
    order = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == sid).with_for_update())
    if order is None:
        order = FicOrderModel(sid=sid, shop_id=shop_id, synced_at=synced_at)
        db.add(order)
        await db.flush()
    elif source_updated_at and order.source_updated_at and source_updated_at < order.source_updated_at:
        return

    order.shop_id = shop_id
    if "buyerMessage" in raw:
        order.buyer_message = message_text(raw["buyerMessage"])
    if "sellerMemo" in raw:
        order.dropship_memo = dropship_memo(raw["sellerMemo"])
    order.platform = _text(raw.get("source"))
    order.platform_order_no = _identifier(raw.get("tid"))
    order.platform_status = _text(raw.get("status") or raw.get("unifiedStatus"))
    order.erp_status = _text(raw.get("sysStatus"))
    if raw.get("isRefund") in (1, "1"):
        order.refund_status = "IN_PROGRESS"
    elif raw.get("hasRefunded") in (1, "1"):
        order.refund_status = "HAS_REFUNDED"
    else:
        order.refund_status = None
    cancel_flag = raw.get("isCancel")
    order.is_cancelled = True if cancelled or cancel_flag in (1, "1") else False if cancel_flag in (0, "0") else None
    order.warehouse_id = _identifier(raw.get("warehouseId"))
    tags = raw.get("tagList")
    order.tags = [str(item["name"]) for item in tags if isinstance(item, dict) and item.get("name")] if isinstance(tags, list) else None
    order.tracking_no = _text(raw.get("outSid"))
    order.logistics_company = _text(raw.get("expressName") or raw.get("expressCompanyName"))
    await sync_mobile(db, order, raw)
    region = {key: raw[key] for key in ("receiverState", "receiverCity", "receiverDistrict") if raw.get(key)}
    order.masked_shipping = region or None
    order.currency = _text(raw.get("currency"))
    order.paid_amount = _money(raw.get("payment"))
    order.shipping_amount = _money(raw.get("postFee"))
    order.refund_amount = _money(raw.get("refundAmount"))
    order.ordered_at = _time(raw.get("created"))
    order.paid_at = _time(raw.get("payTime"))
    order.shipped_at = _time(raw.get("consignTime"))
    order.completed_at = _time(raw.get("endTime"))
    order.source_updated_at = source_updated_at or order.source_updated_at
    order.synced_at = synced_at

    # 查询结果可能省略旧明细，不能据此删除历史。主单锁将同一来源的更新串行化。
    details = (await db.scalars(
        select(FicOrderDetailModel).where(FicOrderDetailModel.order_id == order.id)
    )).all()
    existing = {detail.source_detail_id: detail for detail in details}
    if len(existing) != len(details):
        raise CustomException(msg="本地快麦子订单标识重复，请核对后再同步")
    for key, line in incoming.items():
        line_updated_at = _time(line.get("updTime"))
        detail = existing.get(key)
        if detail is None:
            detail = FicOrderDetailModel(order_id=order.id, source_detail_id=key, product_snapshot=_snapshot(line))
            db.add(detail)
        elif line_updated_at and detail.source_updated_at and line_updated_at < detail.source_updated_at:
            continue
        detail.belong_sid = _identifier(line.get("belongSid"))
        detail.platform_order_no = _identifier(line.get("tid"))
        detail.platform_detail_no = _identifier(line.get("oid"))
        detail.platform_item_id = _identifier(line.get("numIid"))
        detail.platform_sku_id = _identifier(line.get("skuId"))
        detail.erp_item_id = _identifier(line.get("itemSysId"))
        detail.erp_sku_id = _identifier(line.get("skuSysId"))
        detail.product_code = _text(line.get("mainOuterId") or line.get("outerIid"))
        detail.sku_code = _text(line.get("sysOuterId") or line.get("outerId"))
        if "caigouCode" in line:
            detail.km_purchase_code = _identifier(line.get("caigouCode"))
        detail.quantity = _quantity(line)
        detail.paid_amount = _money(line.get("payment"))
        detail.cost_amount = _money(line.get("cost"))
        detail.refund_amount = _money(line.get("refundAmount"))
        detail.platform_status = _text(line.get("status") or line.get("unifiedStatus"))
        detail.erp_status = _text(line.get("sysStatus"))
        detail.refund_status = _text(line.get("refundStatus"))
        detail.fulfillment_status = _text(line.get("unifiedStatus"))
        detail.paid_at = _time(line.get("payTime"))
        detail.shipped_at = _time(line.get("consignTime"))
        detail.completed_at = _time(line.get("endTime"))
        detail.source_updated_at = line_updated_at or detail.source_updated_at
