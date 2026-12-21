"""只同步与分类，不创建采购单、不修改快麦、不发送群消息。"""
import asyncio
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_orders
from app.plugin.module_ecommerce.fic_order.refund_sync import link_refunds
from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.mapping.procurement import CatalogError, ProcurementCatalog

from .model import OrderConfigModel, SourceOrderModel

WAITING = {"WAIT_AUDIT", "WAIT_FINANCE_AUDIT", "WAIT_MANUAL_AUDIT", "FINISHED_AUDIT", "WAIT_EXPRESS_PRINT",
           "WAIT_DELIVERY_PRINT", "WAIT_PACKAGE", "WAIT_WEIGHT", "WAIT_SEND_GOODS", "WAIT_DEST_SEND_GOODS"}
DONE = {"SELLER_SEND_GOODS", "FINISHED", "CLOSED", "CANCEL", "SELLER_CONSIGNED_PART"}
FULFILLMENT_PROGRESS = {"SELLER_CONSIGNED_PART", "SELLER_SEND_GOODS", "FINISHED", "TRADE_FINISHED"}
SOURCE_FLAGS = ("source", "isPresell", "isHalt", "isInterception", "isIntercept", "isAddressException",
                "isRefund", "isCancel", "unifiedStatus", "updTime")
SOURCE_HOLD = "快麦订单挂起、拦截或地址异常"
MANUAL_SYNC_COOLDOWN_KEY = "order:sync:manual_cooldown"
MANUAL_SYNC_COOLDOWN_SECONDS = 60
MANUAL_SYNC_COOLDOWN_MESSAGE = "请求频繁，请等待一分钟后重试！"
RECHECK_REASONS = (
    SOURCE_HOLD, "存在退款，整单暂停", "退款或退款状态不明，整单暂停",
    "产品库规格停用或改码待核验，暂停采购", "快麦未确认原销售子单匹配到目标规格，请人工处理",
    "订单已有档案但销售规格尚未匹配，请人工确认",
    "已有快麦采购关联，禁止自动接手，请人工确认",
    "已有关联采购记录，禁止自动接手，请人工确认",
)
DRAFT_DOMAIN_UNCONFIGURED = "draft_domain_unconfigured"
RECHECK_CODES = {"address_missing", "cost_missing", "mirror_missing", "mapping_missing", "mapping_invalid",
                 "mapping_ambiguous", "product_unavailable", "mapping_unavailable", "preflight_unavailable", "refund_seen",
                 DRAFT_DOMAIN_UNCONFIGURED, "draft_lookup_retry"}


ARCHIVE_BLOCK = "请先完成商品建档和规格关联"


def retry_preparation(row):
    # 只接回预检在建档前拦下的缺档单，外部写入结果未知的订单不能自动重试。
    validation = row.validation or {}
    return row.state == "paused" and (
        (validation.get("code") == "draft_blocked" and ARCHIVE_BLOCK in (row.reason or ""))
        or (validation.get("code") == "mapping_missing" and validation.get("mode") == "preflight"
            and row.reason == "产品库缺少已核验的 1688 规格标识")
    )


def can_recheck_automatically(source):
    return source.reason in RECHECK_REASONS or (source.validation or {}).get("code") in RECHECK_CODES


PURCHASE_SOURCE_CHANGED = "来源状态变化，须人工核对既有采购"
PURCHASE_SALES_REFUND = "销售退款处理中，须核对已关联采购"
EXTERNAL_REFUND_DONE = "外部采购退款已全额退回，核对一致，自动结案"
EXTERNAL_REFUND_PENDING = "外部采购退款处理中，持续跟踪"
EXTERNAL_REFUND_RESULTS = {EXTERNAL_REFUND_DONE, EXTERNAL_REFUND_PENDING}


def has_consignment(line):
    if line.get("sysConsigned") in (1, "1", 2, "2"):
        return True
    value = line.get("consignTime")
    if value in (None, "", 0, "0"):
        return False
    # 快麦待发货明细会返回此默认时间；仅在明确未发货且状态一致时忽略。
    if (value in (946656000000, "946656000000") and line.get("sysConsigned") in (0, "0")
            and line.get("sysStatus") in WAITING and line.get("unifiedStatus") == "WAIT_SEND_GOODS"):
        return False
    return True


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


def purchase_identity(lines):
    keys = ("id", "itemSysId", "skuSysId", "sysOuterId", "num")
    return sorted(tuple(str(line.get(key) or "") for key in keys) for line in lines)


def timestamp(value):
    if value in (None, "", 0, "0"):
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, UTC).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError, OSError):
        raise CustomException(msg="快麦订单时间字段无效，本轮未更新") from None


def purchase_gate(config, store, now=None):
    if not config.auto_purchase_enabled:
        return "总开关关闭，请联系管理员开启"
    if not store or store.is_deleted or not store.dropship_enabled:
        return "单店开关关闭，请联系管理员开启"
    if config.payment_start is None:
        return "未配置首次处理付款起始时间"
    now = now or datetime.now(UTC)
    expires_at = getattr(config, "cli_expires_at", None)
    if expires_at and now.astimezone(UTC).replace(tzinfo=None) >= expires_at:
        return "快麦 CLI 系统授权已达配置的到期时间，请联系管理员更新"
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    start, end = purchase_window(config)
    if not start <= local.time().replace(second=0, microsecond=0, tzinfo=None) <= end:
        return f"自动下单时段外（北京时间 {start:%H:%M}–{end:%H:%M}）"
    return None


def purchase_window(config):
    return (getattr(config, "purchase_window_start", None) or time(9),
            getattr(config, "purchase_window_end", None) or time(17, 30))


class OrderService:
    def __init__(self, db):
        self.db = db

    async def config(self):
        row = await self.db.get(OrderConfigModel, 1)
        if row is None:
            row = OrderConfigModel(id=1, auto_purchase_enabled=False, last_count=0)
            self.db.add(row)
            await self.db.flush()
        return row

    async def save_config(self, data):
        row = await self.db.get(OrderConfigModel, 1, with_for_update=True, populate_existing=True)
        if row is None:
            row = await self.config()
        if data.auto_purchase_enabled and data.payment_start is None:
            raise CustomException(msg="开启前请填写付款起始时间")
        if row.payment_start != data.payment_start:
            # 修改范围后重新扫描，不删除订单历史。
            row.sync_cursor = None
        row.auto_purchase_enabled = data.auto_purchase_enabled
        row.payment_start = data.payment_start
        for field in ("purchase_window_start", "purchase_window_end", "cli_expires_at", "supplier_message",
                      "business_group", "overdue_minutes"):
            if field in data.model_fields_set:
                setattr(row, field, getattr(data, field))
        from .notification import routing
        route = routing(row)
        if route.business and route.business == route.system:
            raise CustomException(msg="代发处理群不能使用 AI 通知群")
        start, end = purchase_window(row)
        if start >= end:
            raise CustomException(msg="采购开始时间必须早于结束时间")
        await self.db.flush()
        return row

    async def classify(self, raw, start, *, catalog=None):
        paid = timestamp(raw.get("payTime"))
        status = raw.get("sysStatus")
        lines = raw.get("orders")
        if raw.get("isCancel") in (1, "1", True) or status in DONE or raw.get("unifiedStatus") in DONE:
            return "excluded", "来源已取消、关闭或发货"
        if paid is None or paid < start or status == "WAIT_BUYER_PAY":
            return "excluded", "未付款或早于付款起始时间"
        if status not in WAITING or raw.get("unifiedStatus") not in (None, "WAIT_SEND_GOODS"):
            return "paused", "来源状态待人工核对"
        if raw.get("source") == "sys":
            return "excluded", "快麦手工单需人工处理"
        if raw.get("isPresell") in (1, "1"):
            return "paused", "快麦预售单需人工处理"
        if any(raw.get(flag) in (1, "1") for flag in ("isHalt", "isInterception", "isIntercept", "isAddressException")):
            return "paused", SOURCE_HOLD
        if not isinstance(lines, list) or not lines:
            return "paused", "缺少商品明细"
        modes = set()
        catalog = catalog if catalog is not None else ProcurementCatalog(self.db)
        if raw.get("isRefund") in (1, "1", True):
            return "paused", "存在退款，整单暂停"
        for line in lines:
            if line.get("refundStatus") != "NO_REFUND" or line.get("isRefund") in (1, "1", True):
                return "paused", "退款或退款状态不明，整单暂停"
            if line.get("sysStatus") in DONE or line.get("unifiedStatus") in DONE or has_consignment(line):
                return "paused", "明细已关闭、部分发货或状态变化"
            if line.get("suits") or line.get("has_suits") or line.get("combineId") not in (None, 0, "0") or line.get("nonConsign") in (1, "1"):
                return "paused", "套装或无需发货明细，转人工处理"
            try:
                quantity = Decimal(str(line.get("num")))
                if not quantity.is_finite() or quantity <= 0:
                    raise ValueError()
            except (InvalidOperation, ValueError):
                return "paused", "商品数量无效"
            try:
                identity = await catalog.identity(line)
            except CatalogError as exc:
                return "paused", exc.message
            mode = identity["mode"]
            if mode not in {"self", "dropship"}:
                return "paused", "规格发货方式未设置"
            modes.add(mode)
        if len(modes) > 1:
            return "paused", "自发与代发混合，整单暂停，请在快麦人工拆单后核对"
        if modes == {"self"}:
            return "self_fulfilled", "全部自发，无需代发采购"
        return "pending", "纯代发，等待本地映射校验"

    async def sync(self, redis, *, review=None, now=None, manual=False):
        # 与配置更新共用行锁，游标和本轮快照同事务写入。
        config = await self.config()
        if config.payment_start is None:
            return {"count": 0, "skipped": "请先配置付款起始时间"}
        token = uuid4().hex
        if not await redis.set("order:sync:lock", token, nx=True, ex=360):
            if manual:
                return {"count": 0, "skipped": MANUAL_SYNC_COOLDOWN_MESSAGE}
            raise CustomException(msg="订单同步正在执行")
        manual_started = False
        try:
            if manual and await redis.exists(MANUAL_SYNC_COOLDOWN_KEY):
                return {"count": 0, "skipped": MANUAL_SYNC_COOLDOWN_MESSAGE}
            async with asyncio.timeout(300), self.db.begin_nested():
                config = await self.db.get(OrderConfigModel, 1, with_for_update=True, populate_existing=True)
                if config.payment_start is None:
                    return {"count": 0, "skipped": "请先配置付款起始时间"}
                initial = config.sync_cursor is None
                start = config.payment_start if initial else max(config.payment_start, config.sync_cursor - timedelta(minutes=10))
                end = now or utcnow()
                if review is None:
                    # 每次提交独立的覆盖区间，恢复时继续未成功的区间。
                    covered = config.sync_cursor or config.payment_start
                    if end <= covered:
                        return {"count": 0, "skipped": "当前同步区间已覆盖"}
                    end = min(end, covered + timedelta(hours=6))
                else:
                    start, end = review
                    initial = False
                if start > end:
                    return {"count": 0, "skipped": "尚未到达付款起始时间"}
                manual_started = manual
                count = 0
                sids = set()
                for cancelled in (False, True):
                    for page in range(1, 501):
                        data = await kuaimai_orders.search(start, end, page, initial=initial, cancelled=cancelled)
                        for raw in data["list"]:
                            sid = str(raw.get("sid") or "")
                            shop = str(raw.get("userId") or "")
                            if not sid or len(sid) > 64 or not shop or len(shop) > 64:
                                raise CustomException(msg="快麦订单缺少有效主单或店铺标识，本轮未更新")
                            state, reason = await self.classify(raw, config.payment_start)
                            row = await self.db.get(SourceOrderModel, sid)
                            new_update = timestamp(raw.get("updTime"))
                            previous_update = timestamp((row.source_flags or {}).get("updTime")) if row else None
                            if previous_update and new_update and new_update < previous_update:
                                continue
                            address = {k: raw.get(k) for k in ("receiverName", "receiverMobile", "receiverPhone", "receiverState", "receiverCity", "receiverDistrict", "receiverTown", "receiverZip", "receiverAddress")}
                            lines = [{**{k: line.get(k) for k in ("id", "sid", "belongSid", "outerId", "sysOuterId", "itemSysId", "skuSysId", "num", "refundStatus", "sysStatus", "unifiedStatus", "isRefund", "sysConsigned", "consignTime", "combineId", "nonConsign")}, "has_suits": bool(line.get("suits"))} for line in (raw.get("orders") or [])]
                            if row is None:
                                row = SourceOrderModel(sid=sid)
                                self.db.add(row)
                            elif row.state in {"reconciling", "purchased"}:
                                # 同步来源不能抹掉采购账本状态，避免再次进入可执行状态。
                                progressed = (raw.get("sysStatus") in FULFILLMENT_PROGRESS
                                              or raw.get("unifiedStatus") in FULFILLMENT_PROGRESS)
                                blocked = cancelled or any(raw.get(flag) in (1, "1") for flag in (
                                    "isCancel", "isHalt", "isInterception", "isIntercept", "isAddressException",
                                ))
                                changed = row.shop_id != shop or row.address != address or purchase_identity(row.lines) != purchase_identity(lines)
                                refunding = raw.get("isRefund") in (1, "1")
                                refunded = raw.get("hasRefunded") in (1, "1") and raw.get("sysStatus") == "CLOSED"
                                if changed or blocked or row.reason == PURCHASE_SOURCE_CHANGED:
                                    reason = PURCHASE_SOURCE_CHANGED
                                elif refunding or refunded:
                                    # 已核实的退款关单不是新的来源异常，其他商品、地址或拦截变化仍优先。
                                    reason = row.reason if row.reason in EXTERNAL_REFUND_RESULTS else PURCHASE_SALES_REFUND
                                elif state != "pending" and not progressed:
                                    reason = PURCHASE_SOURCE_CHANGED
                                elif row.reason == PURCHASE_SALES_REFUND and row.state == "purchased":
                                    reason = "采购已核对，销售退款处理中状态已解除"
                                else:
                                    reason = row.reason
                                state = row.state
                            elif (row.state == "paused" and row.reason not in RECHECK_REASONS
                                  and (state == "pending" or reason in RECHECK_REASONS)):
                                # 同步不是人工恢复操作，不能清掉涨价等采购异常暂停。
                                state, reason = "paused", row.reason
                            source_changed = row.shop_id != shop or row.paid_at != timestamp(raw.get("payTime")) or row.source_status != str(raw.get("sysStatus") or "")[:48]
                            row.shop_id, row.paid_at = shop, timestamp(raw.get("payTime"))
                            row.source_status = str(raw.get("sysStatus") or "")[:48]
                            if row.state != state or row.reason != reason:
                                row.notification = None
                            row.state, row.reason, row.synced_at = state, reason, end
                            if ((row.audit_result or {}).get("state") in ("blocked", "authorized", "matching")
                                    and (state != "self_fulfilled" or row.source_status != "WAIT_AUDIT")):
                                row.audit_result = None
                                row.audit_checked_at = None
                            flags = {k: raw.get(k) for k in SOURCE_FLAGS}
                            if source_changed or row.address != address or row.lines != lines or row.source_flags != flags:
                                # 暂停原因用于资料修复后的自动复核，保留原因并让本轮快照立刻重新纳入预检。
                                if row.state != "paused" or not row.validation or row.validation.get("ok") is not False:
                                    row.validation = None
                                row.checked_at = None
                            row.address, row.lines, row.source_flags = address, lines, flags
                            await sync_sales_order(self.db, raw, end, cancelled=cancelled)
                            await self.db.flush()
                            sids.add(sid)
                            count += 1
                        if not data["hasNext"]:
                            break
                        if not data["list"] or page == 500:
                            raise CustomException(msg="快麦分页未完成，请缩小同步范围；本轮未更新")
                if sids:
                    await link_refunds(self.db, sids)
                if review is None:
                    config.sync_cursor, config.synced_at, config.last_count = end, utcnow(), count
                await self.db.flush()
                return {"count": count}
        finally:
            try:
                if manual_started:
                    await redis.set(MANUAL_SYNC_COOLDOWN_KEY, "1", ex=MANUAL_SYNC_COOLDOWN_SECONDS)
            finally:
                # 仅释放自己的锁，不能删掉过期后下一轮取得的锁。
                await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, "order:sync:lock", token)

    async def page(self, page, size):
        config = await self.config()
        rows = (await self.db.scalars(select(SourceOrderModel).order_by(SourceOrderModel.synced_at.desc(), SourceOrderModel.sid).offset((page-1)*size).limit(size))).all()
        shops = {s.kuaimai_shop_id: s for s in (await self.db.scalars(select(StoreModel).where(StoreModel.kuaimai_shop_id.in_([r.shop_id for r in rows])))).all()}
        return {"total": await self.db.scalar(select(func.count()).select_from(SourceOrderModel)),
                "items": [{"sid": r.sid, "shop_id": r.shop_id, "paid_at": r.paid_at, "source_status": r.source_status,
                           "state": r.state, "reason": r.reason, "synced_at": r.synced_at, "lines": r.lines, "validation": r.validation, "checked_at": r.checked_at, "notification": r.notification,
                           "purchase_block": purchase_gate(config, shops.get(r.shop_id))} for r in rows]}
