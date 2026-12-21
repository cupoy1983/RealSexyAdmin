"""从快麦开放平台读取售后，按工单及工单行写入。"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

from .model import FicOrderDetailModel, FicOrderModel, FicRefundDetailModel, FicRefundModel, FicSyncCheckpointModel
from .sync import _identifier, _money, _text, _time

CHINA = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 200
REFUND_TYPES = {"1", "2", "5", "7", "8"}


async def checkpoint(db, task):
    row = await db.get(FicSyncCheckpointModel, task, with_for_update=True, populate_existing=True)
    if row is None:
        row = FicSyncCheckpointModel(task=task)
        db.add(row)
        await db.flush()
    return row


def _local_time(value):
    return value.replace(tzinfo=UTC).astimezone(CHINA).strftime("%Y-%m-%d %H:%M:%S")


async def refund_page(start, end, page):
    result = await KuaimaiClient(None).list_aftersales({
        "startModified": _local_time(start), "endModified": _local_time(end),
        "asVersion": 2, "pageNo": page, "pageSize": PAGE_SIZE,
    })
    total, rows = result.get("total"), result.get("list")
    if result.get("success") is not True or type(total) is not int or total < 0:
        raise CustomException(msg="快麦售后工单分页响应无效")
    if rows is None and total == 0:
        rows = []
    if not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE)):
        raise CustomException(msg="快麦售后工单未完整返回")
    return rows, total


def match_detail(refund_line, candidates):
    key = (refund_line.platform_order_no, refund_line.platform_item_id, refund_line.platform_sku_id)
    if not all(key):
        return None
    matches = [
        row.id for row in candidates
        if (row.platform_order_no, row.platform_item_id, row.platform_sku_id) == key
    ]
    return matches[0] if len(matches) == 1 else None


async def link_refunds(db, sids):
    """分开到达的售后和销售记录也能在后续同步时关联。"""
    pairs = (await db.execute(
        select(FicRefundModel, FicOrderModel.id)
        .join(FicOrderModel, (FicOrderModel.sid == FicRefundModel.source_sid) &
              (FicOrderModel.shop_id == FicRefundModel.shop_id))
        .where(FicRefundModel.source_sid.in_(sids))
    )).all()
    if not pairs:
        return
    by_id = {row.source_id: order_id for row, order_id in pairs}
    details = defaultdict(list)
    for item in await db.scalars(select(FicOrderDetailModel).where(
        FicOrderDetailModel.order_id.in_(set(by_id.values()))
    )):
        details[item.order_id].append(item)
    for row, order_id in pairs:
        row.order_id = order_id
    for line in await db.scalars(select(FicRefundDetailModel).where(FicRefundDetailModel.refund_id.in_(by_id))):
        line.order_detail_id = match_detail(line, details[by_id[line.refund_id]])


async def store_refund(db, raw, now, *, changed_orders=None):
    kind = _text(raw.get("afterSaleType"))
    if kind not in REFUND_TYPES:
        return False
    identity = _identifier(raw.get("id"))
    modified = _time(raw.get("modified"))
    if not identity or not modified:
        raise CustomException(msg="快麦售后工单缺少编号或更新时间")
    row = await db.get(FicRefundModel, identity)
    if row is not None and row.source_updated_at > modified:
        return True
    changed = row is None or row.source_updated_at != modified or row.workorder_status != _text(raw.get("status")) or not row.order_id
    if row is None:
        row = FicRefundModel(source_id=identity)
        db.add(row)
    row.source_sid = _identifier(raw.get("sid"))
    row.shop_id = _identifier(raw.get("userId"))
    row.platform_refund_id = _identifier(raw.get("platformId"))
    row.platform_order_no = _identifier(raw.get("tid"))
    row.goods_status = _text(raw.get("goodStatus"))
    row.requested_amount = _money(raw.get("refundableMoney"))
    row.aftersale_type = kind
    row.workorder_status = _text(raw.get("status"))
    row.platform_status = _text(raw.get("platformStatus"))
    row.system_refund_amount = _money(raw.get("refundMoney"))
    row.platform_refund_amount = _money(raw.get("rawRefundMoney"))
    row.applied_at = _time(raw.get("applyDate"))
    row.completed_at = _time(raw.get("finished"))
    row.source_updated_at = modified
    row.synced_at = now
    order = await db.scalar(select(FicOrderModel).where(
        FicOrderModel.sid == row.source_sid, FicOrderModel.shop_id == row.shop_id,
    )) if row.source_sid and row.shop_id else None
    row.order_id = order.id if order else None
    if changed_orders is not None and changed and order:
        changed_orders.add(order.id)
    details = (await db.scalars(select(FicOrderDetailModel).where(
        FicOrderDetailModel.order_id == order.id,
    ))).all() if order else []
    await db.flush()
    items = raw.get("items")
    if items is None:
        return True
    if not isinstance(items, list):
        raise CustomException(msg="快麦售后商品明细格式无效")
    seen = set()
    for item in items:
        line_id = _identifier(item.get("id"))
        if not line_id or line_id in seen:
            raise CustomException(msg="快麦售后商品明细编号缺失或重复")
        seen.add(line_id)
        line = await db.get(FicRefundDetailModel, (identity, line_id))
        if line is None:
            line = FicRefundDetailModel(refund_id=identity, source_line_id=line_id)
            db.add(line)
        line.platform_order_no = _identifier(item.get("tid"))
        line.platform_item_id = _identifier(item.get("numIid"))
        line.platform_sku_id = _identifier(item.get("skuId"))
        count = str(item.get("receivableCount") or "")
        line.requested_quantity = int(count) if count.isdecimal() and len(count) < 10 else None
        line.requested_amount = _money(item.get("refundableMoney"))
        line.system_refund_amount = _money(item.get("refundMoney"))
        cents = _money(item.get("rawRefundMoney"))
        line.platform_refund_amount = cents / 100 if cents is not None else None
        line.order_detail_id = match_detail(line, details)
    for old in await db.scalars(select(FicRefundDetailModel).where(
        FicRefundDetailModel.refund_id == identity, FicRefundDetailModel.source_line_id.not_in(seen),
    )):
        await db.delete(old)
    await db.flush()
    return True


async def sync_refunds(db, floor, now: datetime, *, review=None, changed_orders=None):
    async with db.begin_nested():
        progress = await checkpoint(db, "refund")
        if review is None:
            covered = progress.completed_through or floor
            if now <= covered:
                return 0
            start = max(floor, covered - timedelta(minutes=10))
            end = min(now, covered + timedelta(hours=6))
        else:
            start, end = review
        if end <= start:
            return 0
        count, snapshot_total = 0, None
        seen = set()
        for page in range(1, 501):
            rows, total = await refund_page(start, end, page)
            if snapshot_total is not None and snapshot_total != total:
                raise CustomException(msg="快麦售后工单总数在翻页时变化，稍后重试该区间")
            snapshot_total = total
            for raw in rows:
                identity = _identifier(raw.get("id"))
                if not identity or identity in seen:
                    raise CustomException(msg="快麦售后工单分页含重复或缺失编号")
                seen.add(identity)
                count += await store_refund(db, raw, now, changed_orders=changed_orders)
            if len(seen) == total:
                break
        else:
            raise CustomException(msg="快麦售后工单分页超过安全上限，本区间未完成")
        if review is None:
            progress.completed_through = end
        await db.flush()
        return count
