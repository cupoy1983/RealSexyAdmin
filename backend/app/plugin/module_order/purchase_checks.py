"""自动代发采购前的整单校验。"""

from datetime import UTC, timedelta

from httpx import HTTPError
from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_orders
from app.plugin.module_ecommerce.fic_order.model import (
    FicOrderModel,
    FicSyncCheckpointModel,
)
from app.plugin.module_ecommerce.fic_order.purchase_lookup import PurchaseLookupError, check_existing_purchase
from app.plugin.module_ecommerce.fic_order.query import self_store
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.mapping.procurement import CatalogError, ProcurementCatalog, number

from .archive_plan import category_root, prepare_archive
from .model import OrderConfigModel, PurchaseAttemptModel
from .purchase_draft import build_draft_plan
from .repurchase import history, other_purchase, previous_codes, refund_block, unresolved_draft_attempt
from .service import ARCHIVE_BLOCK, OrderService, purchase_gate, purchase_identity, utcnow
from .validation import check_mapping, check_recipient, failure


async def _check_purchase(sale):
    try:
        reference = await check_existing_purchase(sale)
    except PurchaseLookupError as exc:
        raise CatalogError("purchase_lookup_unconfirmed", exc.msg) from None
    except (CustomException, HTTPError):
        codes = any(line.get("caigouCode") for line in (sale.get("orders") or []) + (sale.get("closeOrders") or []))
        if codes:
            raise CatalogError("purchase_seen", "快麦有采购关联，查询结果待人工核实") from None
        raise CatalogError("purchase_lookup_unconfirmed", "快麦外部采购编号查询结果待核实") from None
    if reference is not None:
        raise CatalogError("purchase_seen", reference.reason)


async def inspect_sales_order(db, sid, *, local_first=False):
    order = await db.scalar(select(FicOrderModel).where(FicOrderModel.sid == sid))
    if order is None:
        raise CustomException(msg="销售主单尚未同步")
    past = await history(db, sid)
    codes = await previous_codes(db, sid) if past else set()
    if await db.scalar(select(PurchaseAttemptModel.id).where(
            PurchaseAttemptModel.sid == sid, unresolved_draft_attempt(),
            PurchaseAttemptModel.id.not_in([a.id for a in past])).limit(1)):
        raise CatalogError("purchase_seen", "已有采购执行记录，须先核对")
    if not local_first and await other_purchase(db, sid):
        raise CatalogError("purchase_seen", "已有关联采购记录，禁止自动接手，请人工确认")
    raw = await kuaimai_orders.detail(sid)
    if str(raw.get("userId") or "") != order.shop_id:
        raise CatalogError("shop_changed", "快麦销售订单店铺与本地不同")
    if not local_first and any(line.get("caigouCode") and line["caigouCode"] not in codes for line in (raw.get("orders") or []) + (raw.get("closeOrders") or [])):
        await _check_purchase(raw)
    store = await db.scalar(select(StoreModel).where(
        StoreModel.kuaimai_shop_id == order.shop_id, StoreModel.is_deleted.is_(False), self_store(),
    ))
    if store is None:
        raise CatalogError("not_self_store", "仅已维护的自营店铺进入一键代发")
    if await refund_block(db, order):
        raise CatalogError("refund_seen", "销售订单存在售后工单，需先核对")
    if not local_first and not past:
        await _check_purchase(raw)
    return raw, store


async def inspect_purchase(db, sid, *, now=None, local_first=False):
    now = now or utcnow()
    try:
        raw, store = await inspect_sales_order(db, sid, local_first=local_first)
    except CatalogError as exc:
        return failure(exc.code, exc.message)
    return await quote_sale(db, raw, store, now, local_first=local_first)


async def quote_sale(db, raw, store, now, *, local_first=False):
    """复用同一套最新整单校验。已有草稿的执行入口另行核对归属。"""
    config = await db.get(OrderConfigModel, 1)
    catalog = ProcurementCatalog(db, lock=False)
    start = config.payment_start if config and config.payment_start else now - timedelta(days=30)
    state, reason = await OrderService(db).classify(raw, start, catalog=catalog)
    if state != "pending":
        return failure(state, reason)
    lines = []
    needs_archive = False
    archive_blocks = []
    archive_ids = set()
    try:
        for line in raw["orders"]:
            identity = await catalog.identity(line)
            if identity["kind"] == "library":
                needs_archive = True
                product = identity["product"]
                if product["product_id"] not in archive_ids:
                    archive_ids.add(product["product_id"])
                    try:
                        await prepare_archive(db, product, category_root())
                    except CustomException as exc:
                        archive_blocks.append(exc.msg)
            resolved = await catalog.resolve(line)
            quantity = number(line.get("num"))
            if quantity is None or quantity <= 0 or quantity != quantity.to_integral_value():
                raise CatalogError("quantity_invalid", "商品数量必须为正整数")
            lines.append({**resolved, "cost_price": str(resolved["cost_price"]), "quantity": str(quantity),
                          "line_id": str(line.get("id") or "")})
        check_recipient(raw)
        result = check_mapping(lines)
    except CatalogError as exc:
        result = failure(exc.code, exc.message, lines)
    except CustomException:
        result = failure("mapping_unavailable", "采购资料查询失败，请人工核对", lines)
    refund_progress = await db.get(FicSyncCheckpointModel, "refund")
    runtime_blocks = archive_blocks
    if config is None:
        runtime_blocks.append("订单运行配置未初始化")
    elif reason := purchase_gate(config, store, now.replace(tzinfo=UTC)):
        runtime_blocks.append(reason)
    if not refund_progress or not refund_progress.completed_through or refund_progress.completed_through < now - timedelta(minutes=15):
        runtime_blocks.append("销售退款同步未追上当前采购时间")
    if result["ok"]:
        try:
            plan = build_draft_plan(
                raw, result["lines"], standard_message=config.supplier_message if config else None,
            )
            plan["has_supplier_message"] = bool(plan.pop("supplier_message", None))
            result["draft_plan"] = plan
            if local_first:
                result["draft_warehouse"] = str(raw.get("warehouseId") or "")
                result["draft_identity"] = [list(key) for key in purchase_identity(raw["orders"])]
        except CatalogError as exc:
            runtime_blocks.append(exc.message)
    if needs_archive:
        runtime_blocks.append(ARCHIVE_BLOCK)
    return {**result, "draft_blocks": runtime_blocks,
            "execution_blocks": [*runtime_blocks, "须经系统草稿关联、代发开关和下单前复核，预检不会直接下单"]}
