"""订单 C11–C15：原生草稿只写一次，未知结果只读回查。"""

import json
from datetime import timedelta

from httpx import HTTPError
from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli, kuaimai_orders
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_ecommerce.fic_order.model import FicOrderDetailModel, FicOrderModel, FicPurchaseOrderModel
from app.plugin.module_ecommerce.fic_order.purchase_lookup import (
    PurchaseLookupError, _items, check_existing_purchase, read_linked_purchase,
)

from .model import PurchaseAttemptModel
from .preflight import configuration
from .recovery import OrderRecovery
from .repurchase import previous_codes, refund_block
from .service import DRAFT_DOMAIN_UNCONFIGURED, utcnow

CREATE_PATH = "/trade/orderCaigou/batchCreateCaigouInfo"
SUPPLIER = "0196"


def require(condition, message):
    if not condition:
        raise CustomException(msg=message)


_supplier_cache = None


async def supplier(client):
    global _supplier_cache
    today = (utcnow() + timedelta(hours=8)).date()
    if _supplier_cache and _supplier_cache[0] == today:
        return dict(_supplier_cache[1])
    vendor = await _supplier(client)
    _supplier_cache = (today, vendor)
    return dict(vendor)


async def _supplier(client):
    matches = []
    for page in range(1, 51):
        result = await client.purchase_suppliers(page)
        rows = result.get("list")
        require(result.get("success") is True and isinstance(rows, list), "采购供应商查询未确认")
        matches.extend(row for row in rows if row.get("code") == SUPPLIER)
        total = result.get("total")
        if (total is not None and page * 200 >= int(total)) or (total is None and len(rows) < 200):
            break
        require(rows, "采购供应商分页不完整")
    else:
        raise CustomException(msg="采购供应商分页未完成")
    require(len(matches) == 1 and matches[0].get("name") == "AI采购"
            and str(matches[0].get("status")) == "1" and matches[0].get("id"),
            "快麦供应商 0196 未唯一匹配启用的 AI采购，请人工核对")
    return {"supplierId": numeric_id(matches[0]["id"]), "supplierName": "AI采购", "supplierCode": SUPPLIER}


def numeric_id(value):
    text = str(value)
    require(text.isascii() and text.isdecimal() and len(text) <= 20 and not text.startswith("0"),
            "快麦内部标识无效，请人工确认")
    return int(text)


def identity(lines):
    return sorted([[line.source_detail_id, line.erp_item_id, line.erp_sku_id, line.sku_code,
                    str(int(line.quantity))] for line in lines])


def build_body(order, lines, validation, vendor, closed=()):
    plan = validation["draft_plan"]
    require(order.sid == plan["outer_code"] and order.platform_order_no == plan["source_order_id"]
            and order.warehouse_id and order.warehouse_id == validation["draft_warehouse"]
            and not order.is_cancelled and not order.refund_status, "主单或仓库已变化，请重新同步")
    require(lines and all(line.quantity and line.quantity > 0 and line.quantity == int(line.quantity)
                          and line.erp_item_id and line.erp_sku_id and line.sku_code
                          and (line.platform_order_no or order.platform_order_no) == order.platform_order_no
                          and (not line.km_purchase_code or line.km_purchase_code in closed) for line in lines), "销售子单已有采购或明细不完整，请人工确认")
    require(identity(lines) == sorted(validation["draft_identity"]), "销售子单与最新预检不一致，请重新同步")
    details = []
    for line in lines:
        snapshot = line.product_snapshot or {}
        details.append({
            "sid": numeric_id(order.sid), "tid": order.platform_order_no, "orderId": numeric_id(line.source_detail_id),
            "itemSysId": numeric_id(line.erp_item_id), "skuSysId": numeric_id(line.erp_sku_id),
            "outerId": line.sku_code, "mainOuterId": line.product_code, "warehouseId": numeric_id(order.warehouse_id),
            "title": snapshot.get("title"), "itemPic": snapshot.get("image"),
            "num": int(line.quantity), "editNum": 0, **vendor,
        })
    return {"orderCaigouDtoList": details, "model": 0, "syncMemo": False, "memo": ""}


async def send_once(body):
    global _supplier_cache
    try:
        return await _send_once(body)
    except Exception:
        _supplier_cache = None
        raise


async def _send_once(body):
    data = await kuaimai_cli._run([
        "web", "call-path", CREATE_PATH, "--domain", "订单", "--title", "按订单生成采购单",
        "--content-type", "post_json", "--data", json.dumps(body, ensure_ascii=True, separators=(",", ":")),
    ], writing=True)
    if not isinstance(data, dict) or data.get("result") != 1:
        raise kuaimai_cli.CliFailure("快麦未确认创建草稿", "draft_business_response",
                                    data if isinstance(data, dict) else None)
    result = data.get("data") or {}
    code = result.get("caigouCode") or result.get("purchaseOrderCode")
    return str(code).strip() if code else None


async def local_rows(db, sid):
    order = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == sid).with_for_update())
    require(order, "本地销售主单不存在")
    lines = list(await db.scalars(select(FicOrderDetailModel).where(
        FicOrderDetailModel.order_id == order.id).with_for_update()))
    return order, lines


def pause(row, reason):
    if (row.state, row.reason) != ("paused", reason):
        row.notification = None
    row.state, row.reason = "paused", reason


async def prepare(db, sid):
    """调用方必须先提交本事务。只有持有返回值的本轮任务可发出创建请求。"""
    recovery = OrderRecovery(db)
    row = await recovery.locked_source(sid)
    if row.state != "pending" or await recovery.active(sid):
        return
    if not await configuration(db, utcnow()):
        return
    try:
        order, lines = await local_rows(db, sid)
        closed = await previous_codes(db, sid)
        require(row.validation and row.validation.get("draft_plan") and row.validation.get("draft_identity"),
                "预检已失效，须重新核对")
        if await refund_block(db, order):
            pause(row, "存在销售退款工单，暂停生成采购草稿")
            return
        sale = await kuaimai_orders.detail(sid)
        require(str(sale.get("sid")) == sid and str(sale.get("tid")) == order.platform_order_no
                and str(sale.get("userId")) == order.shop_id, "快麦原销售单归属已变化")
        reference = await check_existing_purchase(sale)
        now = utcnow()
        config = await configuration(db, now)
        require(config and row.paid_at and row.paid_at >= config.payment_start
                and row.checked_at and now - timedelta(minutes=2) <= row.checked_at <= now,
                "付款时间不符合条件或预检、退款同步已过期，请重新预检")
        require(order.shop_id == row.shop_id, "销售订单店铺不一致")
        if reference and reference.code not in closed:
            require(reference.same_items and reference.source_sid == sid and reference.purchase_id and reference.supplier_code == SUPPLIER,
                    reference.reason)
            code, km_id = reference.code, reference.purchase_id
            require(identity(lines) == sorted(row.validation["draft_identity"])
                    and all(line.km_purchase_code in (None, "", code, *closed) for line in lines),
                    "本地销售子单与已有快麦采购关联冲突")
            key = "km:" + km_id
            purchase = await db.get(FicPurchaseOrderModel, key, with_for_update=True)
            require(not purchase or (purchase.order_id == order.id and purchase.km_purchase_code in (None, code)),
                    "该采购单已关联其他销售单")
            require(reference.status == "WAIT_VERIFY" or (purchase and purchase.buyer_order_no),
                    "已有快麦采购单状态不支持自动代发，请核对线上交易")
            require(not await db.scalar(select(FicOrderDetailModel.id).where(
                FicOrderDetailModel.km_purchase_code == code, FicOrderDetailModel.order_id != order.id,
            ).limit(1)), "该采购单已关联其他销售单")
            attempt = await recovery.reserve(sid, draft=True, existing_draft_key=key)
            await link(db, row, attempt, order, lines, code, km_id, purchase,
                       status=reference.status, check_trade=True)
            return attempt.id, None
        require(not await recovery.linked_purchase_exists(sid), "已有本地采购记录，请核对快麦采购单")
        vendor = await supplier(KuaimaiClient(None))
        body = build_body(order, lines, row.validation, vendor, closed)
        attempt = await recovery.reserve(sid, draft=True)
    except (PurchaseLookupError, HTTPError, TimeoutError) as exc:
        reason = exc.msg if isinstance(exc, PurchaseLookupError) else "快麦采购回查暂未完成，系统会自动复查"
        pause(row, reason)
        previous = (row.validation or {}).get("previous_notice") or {}
        if previous.get("reason") == reason:
            row.notification = previous["notification"]
        row.validation = {**row.validation, "code": "draft_lookup_retry"}
        row.checked_at = utcnow()
        return
    except CustomException as exc:
        pause(row, exc.msg)
        return
    row.reason = "采购草稿生成中，禁止重复提交"
    return attempt.id, body


async def confirm(db, sid, attempt_id, code=None, *, acknowledged):
    recovery = OrderRecovery(db)
    row = await recovery.locked_source(sid)
    attempt = await recovery.active(sid)
    if not attempt or attempt.id != attempt_id or attempt.state not in {"draft_pending", "draft_unknown"}:
        return
    order, lines = await local_rows(db, sid)
    validation = attempt.snapshot["validation"]
    require(identity(lines) == sorted(validation["draft_identity"]) and
            order.platform_order_no == validation["draft_plan"]["source_order_id"],
            "来源明细已变化")
    if not code or not acknowledged:
        sale = await kuaimai_orders.detail(sid)
        children = sale.get("orders") or []
        codes = {str(child.get("caigouCode") or "") for child in children}
        require(str(sale.get("sid")) == sid and str(sale.get("tid")) == order.platform_order_no
                and len(children) == len(lines)
                and {str(child.get("id")) for child in children} == {line.source_detail_id for line in lines}
                and len(codes) == 1 and "" not in codes, "草稿回写尚未确认")
        observed_code = codes.pop()
        require(not code or code == observed_code, "采购单号与销售子单不一致")
        code = observed_code
    if not acknowledged:
        reference = await check_existing_purchase(sale)
        require(reference and reference.code == code and reference.same_items, "未查到唯一且归属一致的草稿")
    closed = await previous_codes(db, sid)
    require(code not in closed and all(line.km_purchase_code in (None, "", code, *closed) for line in lines), "销售子单已关联不同采购单")
    header, details, km_id = await read_linked_purchase(KuaimaiClient(None), code)
    expected = [{"itemSysId": line.erp_item_id, "skuSysId": line.erp_sku_id, "num": line.quantity} for line in lines]
    actual = _items(details, sales=False)
    require(header.get("status") == "WAIT_VERIFY" and str(header.get("sourceId")) == sid
            and str(header.get("sourceOrderId")) == order.platform_order_no
            and header.get("supplierCode") == SUPPLIER
            and actual and _items(expected, sales=True) == actual,
            "采购草稿归属、供应商或明细不一致")
    require(not await db.scalar(select(FicOrderDetailModel.id).where(
        FicOrderDetailModel.km_purchase_code == code, FicOrderDetailModel.order_id != order.id,
    ).limit(1)), "该采购单已关联其他销售单")
    purchase = await db.get(FicPurchaseOrderModel, "km:" + km_id, with_for_update=True)
    if not purchase:
        purchase = FicPurchaseOrderModel(key="km:" + km_id, order_id=order.id)
        db.add(purchase)
    require(purchase.order_id == order.id and purchase.km_purchase_code in (None, code), "采购单归属冲突")
    await link(db, row, attempt, order, lines, code, km_id, purchase, check_trade=not acknowledged)


async def link(db, row, attempt, order, lines, code, km_id, purchase, *, status="WAIT_VERIFY", check_trade):
    if purchase is None:
        purchase = FicPurchaseOrderModel(key="km:" + km_id, order_id=order.id)
        db.add(purchase)
    purchase.km_purchase_id, purchase.km_purchase_code = km_id, code
    purchase.km_external_code, purchase.source_platform_order_no = order.sid, order.platform_order_no
    purchase.method = "system"
    purchase.erp_status, purchase.synced_at = status, utcnow()
    for line in lines:
        line.km_purchase_code = code
    attempt.snapshot = {**attempt.snapshot, "km_purchase_code": code, "km_purchase_id": km_id,
                        "draft_verified_at": utcnow().isoformat(), "platform_order_no": order.platform_order_no,
                        "check_trade_before_submit": check_trade or bool(purchase.buyer_order_no)}
    attempt.state = "draft_ready"
    attempt.updated_at = utcnow()
    row.state, row.reason = "reconciling", "快麦采购草稿已关联，等待核对交易"
    row.notification = None
    await db.flush()


async def uncertain(db, sid, attempt_id):
    recovery = OrderRecovery(db)
    row = await recovery.locked_source(sid)
    attempt = await recovery.active(sid)
    if attempt and attempt.id == attempt_id and attempt.state in {"draft_pending", "draft_unknown"}:
        attempt.state, attempt.updated_at = "draft_unknown", utcnow()
        pause(row, "快麦草稿结果不明或归属冲突，请核对，系统会复查且不会重复生成")


async def record_not_sent(db, sid, attempt_id, diagnostic):
    recovery = OrderRecovery(db)
    row = await recovery.locked_source(sid)
    attempt = await recovery.active(sid)
    if not attempt or attempt.id != attempt_id or attempt.state != "draft_pending":
        return
    attempt.state, attempt.active_sid, attempt.updated_at = "draft_not_sent", None, utcnow()
    attempt.snapshot = {**attempt.snapshot, "draft_failure": diagnostic}
    pause(row, "快麦 CLI 订单域未配置，建单请求未发出。配置修复后自动复查")
    row.validation = {**(row.validation or {}), "ok": False, "code": DRAFT_DOMAIN_UNCONFIGURED}
    row.checked_at = utcnow()


async def interrupted(db, now):
    attempt = PurchaseAttemptModel
    return (await db.execute(select(attempt.sid, attempt.id).where(
        attempt.active_sid == attempt.sid,
        attempt.state.in_(("draft_pending", "draft_unknown")),
        attempt.updated_at <= now - timedelta(minutes=10),
    ).order_by(attempt.updated_at).limit(20))).all()
