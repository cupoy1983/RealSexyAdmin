"""快麦一键代发：仅系统草稿可提交，进度结果按快麦采购 ID 和单号双重核对。"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import ali1688_orders, kuaimai_cli, kuaimai_orders
from app.plugin.module_ecommerce.fic_order.model import FicPurchaseOrderModel
from app.plugin.module_ecommerce.fic_order.purchase_lookup import check_existing_purchase
from app.plugin.module_ecommerce.fic_order.query import self_store
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.mapping.procurement import CatalogError

from . import native_draft
from .memo import supplier_message
from .model import OrderConfigModel, PurchaseAttemptModel, SourceOrderModel
from .native_draft import SUPPLIER, numeric_id, pause, require
from .preflight import configuration
from .recovery import OrderRecovery
from .repurchase import other_purchase, refund_block
from .service import PURCHASE_SALES_REFUND, PURCHASE_SOURCE_CHANGED, purchase_gate, utcnow
from .purchase_checks import quote_sale

ACCOUNT = "platform.purchase.accountPage.Y1238-109115"
CREATE = "caigou.purchase.createAliOrder.Y1238-90382"
_buyer_cache = None
TIMEOUT = timedelta(minutes=3)


async def _call(api, payload):
    require(api in (ACCOUNT, CREATE), "未知代发操作")
    # 提交不可自动重试。
    response = await kuaimai_cli._run(
        ["web", "call", api, "--body", json.dumps(payload, ensure_ascii=True, separators=(",", ":"))],
        writing=api != ACCOUNT,
    )
    require(isinstance(response, dict) and response.get("result") == 1
            and response.get("suc", True) is True and isinstance(response.get("data"), dict),
            "快麦代发响应无法确认")
    return response["data"]


async def buyer(now):
    global _buyer_cache
    if _buyer_cache and now < _buyer_cache[0]:
        return _buyer_cache[1]
    result = await _call(ACCOUNT, {"authStatus": 1, "status": 1, "pageNo": 1, "pageSize": 2})
    page = result.get("data") or {}
    records = page.get("records") or []
    require(result.get("code") == "success" and str(page.get("total")) == "1" and len(records) == 1,
            "需要唯一启用且已授权的 1688 采购账号")
    account = records[0]
    require(str(account.get("platform")) == "1688" and account.get("status") == 1
            and account.get("enableStatus") == 1 and isinstance(account.get("accountName"), str) and account["accountName"].strip()
            and int(account.get("lastAuthTime") or 0) > now.replace(tzinfo=UTC).timestamp() * 1000,
            "1688 采购账号不可用或授权已过期")
    expires = datetime.fromtimestamp(int(account["lastAuthTime"]) / 1000, UTC).replace(tzinfo=None)
    value = numeric_id(account["id"]), account["accountName"].strip()
    _buyer_cache = (min(expires, now + timedelta(minutes=5)), value)
    return value


def payload(km_id, account_id, message):
    request = {"purchaseOrderId": numeric_id(km_id)}
    if message:
        request["platformOrderMessage"] = message
    return {"orderMode": 1, "addressType": 1, "addressSuffixType": 0, "tradeType": "alipay",
            "orderIds": str(km_id), "purchaseUserId": account_id, "purchaseOrderRequestVOList": [request]}


async def submit(body):
    require(body.get("orderMode") == 1, "仅支持一键代发")
    global _buyer_cache
    try:
        data = await _call(CREATE, body)
        require(data.get("result") == "success", "快麦未确认受理")
    except Exception:
        _buyer_cache = None
        raise


async def next_work(db, preferred_sid=None):
    # 同一执行意图只提交一次。等待期间只读买家交易列表。
    attempt = PurchaseAttemptModel
    active = select(attempt).where(attempt.method == "system", attempt.active_sid == attempt.sid,
                                     attempt.platform_order_id.is_(None))
    pending = await db.scalar(active.where(attempt.state.in_(("ali_sending", "ali_pending"))))
    if pending:
        if pending.state == "ali_sending" and pending.updated_at > utcnow() - TIMEOUT:
            return
        return "poll", pending.sid, pending.id
    config = await configuration(db, utcnow())
    if not config:
        return
    ready = active.join(SourceOrderModel, SourceOrderModel.sid == attempt.sid).where(
        attempt.state == "draft_ready", SourceOrderModel.state == "reconciling",
    )
    if preferred_sid:
        ready = ready.where(attempt.sid == preferred_sid)
    sid = await db.scalar(ready.order_by(attempt.updated_at, attempt.id).with_only_columns(attempt.sid).limit(1))
    if sid:
        return "prepare", sid, None


def targets(validation):
    return sorted((line["line_id"], line["offer_id"], line["spec_id"], Decimal(line["quantity"]))
                  for line in validation["lines"])


async def _validate(db, row, attempt, config, store):
    sid, snapshot = row.sid, attempt.snapshot
    order, lines = await native_draft.local_rows(db, sid)
    code, km_id = snapshot["km_purchase_code"], snapshot["km_purchase_id"]
    purchase = await db.get(FicPurchaseOrderModel, "km:" + km_id, with_for_update=True)
    require(purchase and purchase.order_id == order.id and purchase.method == "system"
            and purchase.km_purchase_code == code and (purchase.erp_status == "WAIT_VERIFY" or purchase.buyer_order_no)
            and order.shop_id == row.shop_id and not order.is_cancelled
            and not order.refund_status and lines and all(line.km_purchase_code == code for line in lines),
            "系统采购草稿已有变化，禁止自动接手")
    require(not await other_purchase(db, sid, purchase.key), "同一销售单已有其他采购记录")
    account_id, buyer_login = await buyer(utcnow())
    raw = await kuaimai_orders.detail(sid)
    require(str(raw.get("userId")) == row.shop_id and str(raw.get("tid")) == order.platform_order_no
            and str(raw.get("warehouseId")) == order.warehouse_id and not raw.get("closeOrders"),
            "销售订单归属、仓库或子单已变化")
    # 原生代发通过销售子单关联传址，只比较可见快照，不解密、不拼装收件信息。
    fields = ("receiverName", "receiverMobile", "receiverPhone", "receiverState", "receiverCity",
              "receiverDistrict", "receiverTown", "receiverZip", "receiverAddress")
    require(all((raw.get(key) or "") == (snapshot["address"].get(key) or "") for key in fields),
            "销售收货信息已变化，请人工核对")
    require(order.platform_order_no and str(raw.get("sid")) == sid and raw.get("orders")
            and all(line.get("caigouCode") == code for line in raw["orders"]), "销售子单采购关联已变化")
    verified = snapshot.get("draft_verified_at")
    recent = (verified and snapshot.get("platform_order_no") == order.platform_order_no
              and timedelta(0) <= utcnow() - datetime.fromisoformat(verified) <= timedelta(minutes=2))
    if not recent:
        ref = await check_existing_purchase(raw)
        require(ref and ref.code == code and ref.purchase_id == km_id and ref.same_items
                and (ref.status == "WAIT_VERIFY" or purchase.buyer_order_no) and ref.supplier_code == SUPPLIER,
                "原生草稿归属、供应商、状态或商品数量不符")
    quote = await quote_sale(db, raw, store, utcnow(), local_first=True)
    require(quote["ok"], quote["reason"])
    original = snapshot["validation"]
    require(not quote["draft_blocks"] and quote["draft_identity"] == original["draft_identity"]
            and targets(quote) == targets(original),
            "销售明细或采购映射改变，须人工复核")
    require(not await refund_block(db, order), "销售订单出现退款工单")
    now = utcnow()
    require(await configuration(db, now) and not purchase_gate(config, store, now.replace(tzinfo=UTC)),
            "采购门禁或退款同步进度已变化")
    receipt = purchase.buyer_order_no
    if not receipt and snapshot.get("check_trade_before_submit"):
        receipt = await ali1688_orders.order_by_external_id(row.paid_at, now, order.platform_order_no)
    body = None if receipt else payload(km_id, account_id, supplier_message(raw, config.supplier_message))
    return body, buyer_login, quote["cost_total"], order.platform_order_no, receipt


async def reserve(db, sid):
    recovery = OrderRecovery(db)
    row = await recovery.locked_source(sid)
    attempt = await db.scalar(select(PurchaseAttemptModel).where(
        PurchaseAttemptModel.active_sid == sid,
    ).with_for_update().execution_options(populate_existing=True))
    if (not attempt or attempt.state != "draft_ready" or attempt.method != "system"
            or row.state != "reconciling" or attempt.platform_order_id):
        return
    now = utcnow()
    config = await configuration(db, now)
    store = await db.scalar(select(StoreModel).where(
        StoreModel.kuaimai_shop_id == row.shop_id, StoreModel.is_deleted.is_(False), self_store(),
    ))
    if not config or not store or purchase_gate(config, store, now.replace(tzinfo=UTC)):
        attempt.updated_at = now
        return
    try:
        require(row.reason not in (PURCHASE_SOURCE_CHANGED, PURCHASE_SALES_REFUND), "销售单在建草稿后发生变化")
        require(row.paid_at and row.paid_at >= config.payment_start, "销售单付款时间不符合要求")
        body, buyer_login, cost_total, platform_no, receipt = await _validate(db, row, attempt, config, store)
    except (CustomException, CatalogError, ValueError, TypeError, KeyError) as exc:
        reason = exc.msg if isinstance(exc, CustomException) else "下单前资料不完整，请人工核对"
        pause(row, exc.message if isinstance(exc, CatalogError) else reason)
        return
    # 网络预检期间不占用配置行。提交意图前短暂串行化，使用当前读重新检查开关和在途任务。
    current = await db.get(OrderConfigModel, 1, with_for_update=True, populate_existing=True)
    current_store = await db.scalar(select(StoreModel).where(
        StoreModel.kuaimai_shop_id == row.shop_id, StoreModel.is_deleted.is_(False), self_store(),
    ).with_for_update().execution_options(populate_existing=True))
    if (not current or purchase_gate(current, current_store, utcnow().replace(tzinfo=UTC))
            or row.paid_at < current.payment_start):
        return
    if await db.scalar(select(PurchaseAttemptModel.id).where(
        PurchaseAttemptModel.state.in_(("ali_sending", "ali_pending")),
        PurchaseAttemptModel.active_sid.is_not(None),
    ).limit(1).with_for_update()):
        return
    attempt.snapshot = {**attempt.snapshot, "buyer_login": buyer_login, "cost_total": cost_total,
                        "platform_order_no": platform_no,
                        "submitted_at": utcnow().isoformat()}
    if receipt:
        attempt.snapshot = {**attempt.snapshot, "ali_receipt": receipt}
        attempt.state = "intent"
        row.reason = "已找到 1688 候选交易，等待详情核对"
    else:
        attempt.state = "ali_sending"
        row.reason = "已登记 1688 代发提交意图，禁止重复提交"
    attempt.updated_at = utcnow()
    await db.flush()
    return attempt.id, body


async def poll(db, sid, attempt_id):
    """通过原销售平台单号发现候选交易，先持久化编号，再单独核验详情。"""
    row = await OrderRecovery(db).locked_source(sid)
    attempt = await db.get(PurchaseAttemptModel, attempt_id, with_for_update=True, populate_existing=True)
    if not attempt or attempt.active_sid != sid or attempt.state not in ("ali_sending", "ali_pending"):
        return False
    now = utcnow()
    snap = attempt.snapshot
    number = snap.get("platform_order_no") or ((snap.get("validation") or {}).get("draft_plan") or {}).get("source_order_id")
    if number and row.paid_at:
        retry_at = snap.get("lookup_after")
        if retry_at and now < datetime.fromisoformat(retry_at) and now - attempt.updated_at < TIMEOUT:
            return False
        try:
            candidate = await ali1688_orders.order_by_external_id(row.paid_at, now, number)
        except (CustomException, TimeoutError) as exc:
            candidate = None
            if isinstance(exc, CustomException) and "未返回唯一" in exc.msg:
                attempt.snapshot = {**snap, "ali_conflict": True}
                attempt.state, attempt.updated_at = "intent", now
                pause(row, "平台订单号对应多笔或无效交易，请人工在快麦和 1688 核对，禁止重复下单")
                return False
        if candidate:
            attempt.snapshot = {**snap, "ali_receipt": candidate, "platform_order_no": number}
            attempt.state, attempt.updated_at = "intent", now
            row.reason = "已找到 1688 候选交易，等待详情核对"
            return True
        if now - attempt.updated_at < TIMEOUT:
            delay = min(60, 15 * 2 ** min(2, snap.get("lookup_count", 0)))
            attempt.snapshot = {**snap, "lookup_after": (now + timedelta(seconds=delay)).isoformat(),
                                "lookup_count": snap.get("lookup_count", 0) + 1}
            return False
    attempt.state, attempt.updated_at = "intent", now
    pause(row, "未查到唯一的 1688 交易，请人工在快麦和 1688 核对，禁止重复下单")
    return False
