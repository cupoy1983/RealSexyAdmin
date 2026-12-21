"""自营纯自发订单普通审核。写请求前持久化意图，回查原单确认状态。"""
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import or_, select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.core.logger import logger
from app.plugin.infra.integration import kuaimai_orders
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel, FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.query import self_store
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.mapping.procurement import CatalogError, ProcurementCatalog, number

from .model import OrderConfigModel, PurchaseAttemptModel, SourceOrderModel
from .notification import routing, send_group
from .repurchase import other_purchase, refund_block
from .schema import AuditSettings
from .service import OrderService, purchase_identity, timestamp, utcnow

APPROVED = {"FINISHED_AUDIT", "WAIT_EXPRESS_PRINT", "WAIT_DELIVERY_PRINT", "WAIT_PACKAGE",
            "WAIT_WEIGHT", "WAIT_SEND_GOODS", "SELLER_SEND_GOODS", "FINISHED"}


PROVIDERS = {"cainiao": 2, "pdd": 6, "douyin": 12, "jd": 10}
SOURCES = {"tb": "cainiao", "tm": "cainiao", "1688": "cainiao", "pdd": "pdd",
           "jd": "jd", "dy": "douyin", "douyin": "douyin", "fxg": "douyin"}


async def template_options(db):
    warehouses = await db.scalars(select(FicOrderModel.warehouse_id).distinct().where(
        FicOrderModel.warehouse_id.is_not(None)).order_by(FicOrderModel.warehouse_id).limit(20))
    names = {p: set() for p in PROVIDERS}
    for warehouse in warehouses:
        if not warehouse.isdigit() or not int(warehouse):
            continue
        for item in await kuaimai_orders.templates(warehouse):
            for p, code in PROVIDERS.items():
                if item.get("wlbTemplateType") == code:
                    names[p].add(item["templateName"])
    return {p: sorted(values) for p, values in names.items()}


async def resolve_template(warehouse, rule, directory=None):
    items = await kuaimai_orders.templates(warehouse) if directory is None else directory[warehouse]
    matches = [item for item in items if item["templateName"] == rule.template_name
               and item.get("wlbTemplateType") == PROVIDERS[rule.platform]]
    if len(matches) != 1:
        raise CustomException(msg="仓库面单模板名称不存在或重名")
    return kuaimai_orders.positive_id(str(matches[0]["templateId"]).removeprefix("w"))


def in_window(policy, now):
    local = (now + timedelta(hours=8)).strftime("%H:%M")
    if policy.start <= policy.end:
        return policy.start <= local <= policy.end
    return local >= policy.start or local <= policy.end


def fingerprint(text):
    return sha256(text.encode()).hexdigest()


async def confirm_message(db, sid, actor, received):
    row = await db.get(SourceOrderModel, sid, with_for_update=True)
    info = (row.audit_result or {}) if row else {}
    if (info.get("state") != "blocked" or not info.get("message_key")
            or row.source_status != "WAIT_AUDIT" or row.state != "self_fulfilled"
            or received.isoformat() < info["held_since"]):
        return "当前无待确认的买家留言，请核对原单"
    row.audit_result = {"state": "authorized", "reason": "留言已确认，等待订单复核",
                        "approval": info["message_key"], "actor": actor}
    return "已确认买家留言，下一轮复核后按设置处理"


async def save_settings(db, data):
    config = await db.get(OrderConfigModel, 1, with_for_update=True)
    if not config:
        config = await OrderService(db).config()
    if data.enabled:
        if not config.payment_start:
            raise CustomException(msg="请先配置销售订单付款起始时间")
    config.audit_config = data.model_dump()
    await db.flush()


def match_template(raw, grams, rules):
    platform = SOURCES.get(raw.get("source"))
    if not platform or platform == "sys":
        raise CustomException(msg="销售平台未确认")
    tags = {t.get("name") for t in raw.get("tagList") or [] if isinstance(t, dict)}
    channel = ""
    if raw.get("source") == "1688":
        fx = raw.get("ifPlatformFx")
        if fx in (True, "1", "true"):
            channels = {r.channel_tag for r in rules if r.platform == platform and r.channel_tag in tags and r.channel_tag}
            if len(channels) != 1:
                raise CustomException(msg="1688 分销渠道标签缺失或不唯一")
            channel = channels.pop()
        elif fx not in (False, "0", "false"):
            raise CustomException(msg="1688 分销身份不明")
    matched = [r for r in rules if r.platform == platform and r.channel_tag == channel and r.min_g <= grams < r.max_g]
    if len(matched) != 1:
        raise CustomException(msg="未匹配唯一的快递模板规则")
    return matched[0]


async def evaluate(db, row, sale, raw, config, policy, directory):
    if (str(raw.get("sid")) != row.sid or str(raw.get("userId")) != row.shop_id
            or raw.get("source") != sale.platform or sale.shop_id != row.shop_id):
        raise CustomException(msg="订单或店铺身份已变化")
    if any(raw.get(k) in (True, "1", "true") for k in ("canMerge", "isCanMerge", "needMerge")):
        raise CustomException(msg="存在待合并订单，请在快麦合并后复核")
    if any(item.get("isStockOut") in (1, "1") or item.get("stockStatus") == "INSUFFICIENT"
           for item in [raw, *(raw.get("orders") or [])]):
        raise CustomException(msg="自发商品缺货，请人工采购")
    if raw.get("stockStatus") != "NORMAL":
        raise CustomException(msg="库存未分配或状态未确认")
    if (sale.is_cancelled or sale.shipped_at or sale.erp_status != "WAIT_AUDIT"
            or raw.get("sysStatus") != "WAIT_AUDIT" or raw.get("unifiedStatus") != "WAIT_SEND_GOODS"
            or raw.get("isRefund") not in (0, "0") or raw.get("hasRefunded") in (1, "1")
            or raw.get("isExcep") in (1, "1") or raw.get("canDelivered") in (0, "0")
            or raw.get("outSid") or raw.get("closeOrders")):
        raise CustomException(msg="订单状态变化、存在售后或物流异常")
    if any(k in str(raw.get("sellerMemo") or "") for k in policy.keywords):
        raise CustomException(msg="商家备注命中关键词，请人工处理")
    message = str(raw.get("buyerMessage") or "").strip()
    if policy.hold_message and message and fingerprint(message) != (row.audit_result or {}).get("approval"):
        raise CustomException(msg="存在买家留言，确认后可在群内 @机器人 审核 系统单号")
    if await refund_block(db, sale) or await other_purchase(db, row.sid) or await db.scalar(
        select(PurchaseAttemptModel.id).where(PurchaseAttemptModel.sid == row.sid).limit(1)
    ):
        raise CustomException(msg="存在关联采购或售后记录")
    catalog = ProcurementCatalog(db)
    state, reason = await OrderService(db).classify(raw, config.payment_start, catalog=catalog)
    if state != "self_fulfilled":
        raise CustomException(msg=reason if state != "pending" else "订单已变更为代发")
    if purchase_identity(raw["orders"]) != purchase_identity(row.lines):
        raise CustomException(msg="销售子单或数量变化，等待同步")
    if len({str(line.get("id")) for line in raw["orders"]}) != len(raw["orders"]):
        raise CustomException(msg="销售子单重复")
    weight = number(raw.get("weight"))
    if not weight:
        raise CustomException(msg="快麦订单重量缺失或无效")
    grams = weight * 1000
    for line in raw["orders"]:
        if (line.get("caigouCode") or line.get("stockStatus") != "NORMAL"
                or line.get("sysStatus") != "WAIT_AUDIT"
                or line.get("isStockOut") in (1, "1") or not line.get("id")):
            raise CustomException(msg="子单采购、库存或身份异常")
        identity = await catalog.identity(line)
        if identity["kind"] != "kuaimai" or identity["mode"] != "self":
            raise CustomException(msg="未确认自发档案")
        qty = number(line.get("num"))
        if not qty or qty != qty.to_integral_value():
            raise CustomException(msg="商品数量无效")
    rule = match_template(raw, grams, policy.rules)
    warehouse = kuaimai_orders.positive_id(raw.get("warehouseId"))
    return {"grams": str(grams), "template": await resolve_template(warehouse, rule, directory),
            "warehouse": warehouse, "provider": PROVIDERS[rule.platform]}


def template_matches(raw, info):
    return (str(raw.get("expressTemplateId")) == info["template"]
            and raw.get("wlbTemplateType") == info["provider"]
            and str(raw.get("warehouseId")) == info["warehouse"])


def record(row, state, reason, **context):
    previous = row.audit_result or {}
    row.audit_result = {"state": state, "reason": reason, **context}
    if state == "template_ready":
        if "approval" in previous:
            row.audit_result.update(approval=previous["approval"], actor=previous.get("actor"))
    if state in ("matching", "blocked"):
        for key in ("approval", "actor", "assigned"):
            if key in previous and (key == "assigned" or "message_key" not in context):
                row.audit_result[key] = previous[key]
    if previous.get("reason") == reason and previous.get("message_key") == context.get("message_key") and previous.get("notified"):
        row.audit_result["notified"] = True
    row.audit_checked_at = utcnow()


async def reserve(db, sid, raw, directory=None):
    now = utcnow()
    cfg = await db.get(OrderConfigModel, 1, with_for_update=True)
    policy = AuditSettings.model_validate(cfg.audit_config or {}) if cfg else None
    if not policy or not policy.enabled:
        return False
    row = await db.get(SourceOrderModel, sid, with_for_update=True, populate_existing=True)
    if not row:
        return False
    previous = row.audit_result or {}
    if previous.get("state") == "template_ready" and not policy.submit_audit:
        return False
    if previous.get("state") in ("submitted", "unknown", "confirmed", "rejected", "changed"):
        if previous["state"] in ("submitted", "unknown"):
            reconcile(row, raw)
        return False
    if (row.state != "self_fulfilled" or row.source_status != "WAIT_AUDIT" or not cfg.payment_start
            or not row.paid_at or row.paid_at < cfg.payment_start):
        return False
    if not in_window(policy, now) or row.paid_at > now - timedelta(minutes=policy.delay_minutes):
        return False
    if not await db.scalar(select(StoreModel.id).where(StoreModel.kuaimai_shop_id == row.shop_id,
            StoreModel.audit_enabled.is_(True), StoreModel.is_deleted.is_(False), self_store()).with_for_update()):
        return False
    sale = await db.scalar(select(FicOrderModel).join(StoreModel, StoreModel.kuaimai_shop_id == FicOrderModel.shop_id)
                           .where(FicOrderModel.sid == sid, StoreModel.is_deleted.is_(False), self_store()))
    progress = await db.get(FicSyncCheckpointModel, "refund")
    if not sale or not progress or not progress.completed_through or progress.completed_through < now - timedelta(minutes=15):
        record(row, "blocked", "店铺或退款同步进度未确认")
        return False
    try:
        paid = timestamp(raw.get("payTime"))
        if paid and paid > now - timedelta(minutes=policy.delay_minutes):
            return False
        details = await evaluate(db, row, sale, raw, cfg, policy, directory)
    except (CustomException, CatalogError) as exc:
        reason = exc.msg if isinstance(exc, CustomException) else exc.message
        extra = {}
        if reason.startswith("存在买家留言"):
            key = fingerprint(str(raw["buyerMessage"]).strip())
            same = previous.get("message_key") == key
            extra = {"message_key": key, "held_since": previous["held_since"] if same else now.isoformat()}
        record(row, "blocked", reason, **extra)
        return False
    if previous.get("assigned") and not template_matches(raw, previous["assigned"]):
        record(row, "matching", "面单修改未确认，请核对快麦模板")
        return False
    if not template_matches(raw, details):
        if previous.get("assigned"):
            record(row, "blocked", "模板规则发生变化，请人工核对")
            return False
        record(row, "matching", "等待快麦确认面单模板", assigned=details)
        return details
    if not policy.submit_audit:
        record(row, "template_ready", "快递模板已确认，待人工审核", **details)
        return False
    record(row, "submitted", "等待快麦审核结果", **details)
    return True


def reconcile(row, raw):
    result = row.audit_result
    context = {key: result[key] for key in ("template", "warehouse", "provider")}
    if str(raw.get("sid")) != row.sid or str(raw.get("userId")) != row.shop_id:
        record(row, "unknown", "回查订单身份不符，请人工核对", **context)
    elif raw.get("sysStatus") in APPROVED:
        if not template_matches(raw, context):
            record(row, "changed", "审核后模板变化，请人工核对", **context)
        else:
            record(row, "confirmed", "快麦已审核，模板一致", **context)
    else:
        record(row, "unknown", "审核结果待核对，仅回查原单", **context)


async def check_order(sid, raw, directory):
    warehouse = str(raw.get("warehouseId") or "")
    if raw.get("sysStatus") == "WAIT_AUDIT" and warehouse not in directory:
        try:
            directory[warehouse] = await kuaimai_orders.templates(warehouse)
        except CustomException as exc:
            logger.warning("仓库面单读取失败，类型 {}", type(exc).__name__)
            directory[warehouse] = []
    async with async_db_session() as db, db.begin():
        return await reserve(db, sid, raw, directory)


async def process(sid, directory):
    raw = await kuaimai_orders.detail(sid)
    decision = await check_order(sid, raw, directory)
    if not decision:
        return
    if isinstance(decision, dict):
        try:
            await kuaimai_orders.assign_template(sid, decision["warehouse"], decision["template"])
        except Exception as exc:
            logger.warning("面单修改回执未知，类型 {}", type(exc).__name__)
        latest = await kuaimai_orders.detail(sid)
        decision = await check_order(sid, latest, directory)
        if decision is not True:
            return
    # 意图已提交。即使网络断开或进程重启，也不重复发送。
    try:
        accepted = await kuaimai_orders.audit_one(sid)
    except Exception as exc:
        logger.warning("审单回执未知，类型 {}", type(exc).__name__)
        accepted = None
    latest = await kuaimai_orders.detail(sid)
    async with async_db_session() as db, db.begin():
        row = await db.get(SourceOrderModel, sid, with_for_update=True)
        if row and (row.audit_result or {}).get("state") in ("submitted", "unknown"):
            reconcile(row, latest)
            if accepted is False and row.audit_result["state"] == "unknown" and latest.get("sysStatus") == "WAIT_AUDIT":
                record(row, "rejected", "快麦拒绝审核，请人工核对")


async def candidates(db):
    cfg = await db.get(OrderConfigModel, 1)
    if not cfg or not cfg.payment_start or not (cfg.audit_config or {}).get("enabled"):
        return []
    row = SourceOrderModel
    state = row.audit_result["state"].as_string()
    policy = AuditSettings.model_validate(cfg.audit_config)
    now = utcnow()
    eligible_states = ["blocked", "authorized", "matching"]
    if policy.submit_audit:
        eligible_states.append("template_ready")
    pending = ((row.state == "self_fulfilled") & (row.source_status == "WAIT_AUDIT")
               & (row.paid_at >= cfg.payment_start) & (row.paid_at <= now - timedelta(minutes=policy.delay_minutes))
               & or_(state.is_(None), state.in_(eligible_states)))
    return list(await db.scalars(select(row.sid).join(StoreModel, StoreModel.kuaimai_shop_id == row.shop_id)
        .where(StoreModel.is_deleted.is_(False), self_store(), StoreModel.audit_enabled.is_(True),
               or_(pending if in_window(policy, now) else False, state.in_(["submitted", "unknown"])))
        .order_by(row.audit_checked_at, row.paid_at, row.sid).limit(20)))


async def run_batch():
    async with async_db_session() as db:
        sids = await candidates(db)
    directory = {}
    failed = False
    for sid in sids:
        try:
            await process(sid, directory)
        except Exception as exc:
            failed = True
            logger.warning("单笔审单核对未完成，类型 {}", type(exc).__name__)
            async with async_db_session() as db, db.begin():
                row = await db.get(SourceOrderModel, sid, with_for_update=True)
                if row:
                    row.audit_checked_at = utcnow()
                    if (row.audit_result or {}).get("state") in (None, "blocked"):
                        record(row, "blocked", "审单资料读取失败")
    if failed:
        return "failed"
    return None if sids else "skipped"


async def notify_audits(db, redis):
    cfg = await db.get(OrderConfigModel, 1)
    policy = (cfg.audit_config or {}) if cfg else {}
    if not policy.get("enabled"):
        return
    row = SourceOrderModel
    state = row.audit_result["state"].as_string()
    rows = await db.scalars(select(row).where(
        row.audit_result["notified"].as_boolean().is_(None),
        or_(state.in_(["changed", "unknown", "rejected"]), (state == "matching") & (row.audit_result["reason"].as_string() != "等待快麦确认面单模板"),
            (state == "blocked") & (row.source_status == "WAIT_AUDIT")),
    ).limit(10).with_for_update())
    for order in rows:
        try:
            await send_group(redis, f"自发审单提醒，系统单号 {order.sid}，{order.audit_result['reason']}，请核对原单。",
                             target=routing(cfg).business)
        except Exception as exc:
            logger.warning("自发审单通知未确认，类型 {}", type(exc).__name__)
            continue
        order.audit_result = {**order.audit_result, "notified": True}
