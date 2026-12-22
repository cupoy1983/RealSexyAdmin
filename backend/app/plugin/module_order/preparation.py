"""自动建档、绑定来源及回查销售匹配。采购提交由单独的流程控制。"""

import asyncio
from datetime import timedelta

from sqlalchemy import or_, select

from app.core.base_schema import AuthSchema
from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli, kuaimai_orders
from app.plugin.module_ecommerce.fic_order.model import FicOrderDetailModel, FicOrderModel, FicSyncCheckpointModel
from app.plugin.module_ecommerce.fic_order.query import self_store
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.archive.service import ProductArchiveService
from app.plugin.module_product.library.query_service import batch_fill_source_spec_ids
from app.plugin.module_product.mapping.procurement import CatalogError, ProcurementCatalog, number, target_from_row

from .archive_plan import prepare_archive
from .model import OrderConfigModel, SourceOrderModel
from .service import OrderService, purchase_gate, retry_preparation, utcnow
from .purchase_checks import inspect_sales_order


async def candidates(db, batch):
    detail, sale = FicOrderDetailModel, FicOrderModel
    unmatched = select(detail.id).where(
        detail.order_id == sale.id, detail.sku_code.is_not(None),
        or_(detail.erp_item_id.is_(None), detail.erp_item_id == "0",
            detail.erp_sku_id.is_(None), detail.erp_sku_id == "0"),
    ).correlate(sale).exists()
    return list(await db.scalars(select(SourceOrderModel.sid).join(sale, sale.sid == SourceOrderModel.sid)
        .join(StoreModel, StoreModel.kuaimai_shop_id == sale.shop_id).where(
            SourceOrderModel.sid.in_(batch), StoreModel.dropship_enabled.is_(True),
            StoreModel.is_deleted.is_(False), self_store(), unmatched,
        ).order_by(SourceOrderModel.paid_at, SourceOrderModel.sid).limit(10)))


async def verified_specs(product):
    """只按 1688 商品 ID 和 skuId 唯一匹配，缺失时才读快麦货源。"""
    active = [sku for sku in product["skus"] if sku["is_active"]]
    missing = [sku for sku in active if not sku["source_spec_id"]]
    known = [str(s["source_spec_id"]).strip() for s in active if s["source_spec_id"]]
    if any(value.lower() in {"", "0", "null", "none"} for value in known) or len(set(known)) != len(known):
        raise CustomException(msg="产品库 1688 specId 无效或重复，请人工核对")
    if not missing:
        return product, []
    offer = str(product["source_id"])
    if not offer.isdigit() or int(offer) <= 0 or any(
        not str(s["source_sku_id"] or "").isdigit() or int(s["source_sku_id"]) <= 0 for s in active
    ):
        raise CustomException(msg="缺少有效的 1688 商品或 SKU 标识，无法补充 specId")
    data = await kuaimai_cli.call(kuaimai_cli.FETCH, {
        "platform": "1688", "platformSource": "1688", "productIds": offer,
    })
    rows = data.get("result")
    if not isinstance(rows, list) or any(
        not isinstance(r, dict) or str(r.get("productId")) != offer for r in rows
    ):
        raise CustomException(msg="快麦返回的 1688 商品与产品库不一致")
    updates = []
    verified = {}
    for sku in active:
        source_id = str(sku["source_sku_id"])
        matched = [r for r in rows if str(r.get("skuId")) == source_id]
        if len(matched) != 1:
            raise CustomException(msg="1688 SKU 未唯一匹配，不能自动补充 specId")
        spec = target_from_row(matched[0])["spec_id"].strip()
        if (spec.lower() in {"", "0", "null", "none"} or spec in verified.values()
                or (sku["source_spec_id"] and sku["source_spec_id"] != spec)):
            raise CustomException(msg="1688 specId 缺失、重复或与产品库冲突，请人工核对")
        verified[sku["product_sku_id"]] = spec
        if not sku["source_spec_id"]:
            updates.append(dict(product_sku_id=sku["product_sku_id"], source_id=offer,
                                source_sku_id=source_id, source_spec_id=spec))
    skus = [{**sku, "source_spec_id": verified[sku["product_sku_id"]]} if sku["is_active"] else sku
            for sku in product["skus"]]
    return {**product, "skus": skus}, updates


async def prepare_order(db, redis, sid, root):
    row = await db.get(SourceOrderModel, sid, with_for_update=True, populate_existing=True)
    config = await db.get(OrderConfigModel, 1)
    now = utcnow()
    if not row or not config or not config.auto_purchase_enabled or not config.payment_start:
        return
    if row.state != "pending" and not retry_preparation(row):
        return
    progress = await db.get(FicSyncCheckpointModel, "refund")
    if not progress or not progress.completed_through or progress.completed_through < now - timedelta(minutes=15):
        return
    try:
        raw, store = await inspect_sales_order(db, sid)
        if purchase_gate(config, store):
            return
        catalog = ProcurementCatalog(db, lock=False)
        state, reason = await OrderService(db).classify(raw, config.payment_start, catalog=catalog)
        if state != "pending":
            raise CustomException(msg=reason)
        plans, targets, updates = {}, {}, []
        for line in raw["orders"]:
            identity = await catalog.identity(line)
            if identity["kind"] != "library":
                await catalog.resolve(line)
                # Exact ERP-linked lines need no preparation. An unmatched legacy item needs human review.
                if any(str(line.get(key) or "0") == "0" for key in ("itemSysId", "skuSysId")):
                    raise CustomException(msg="订单已有档案但销售规格尚未匹配，请人工确认")
                continue
            product = identity["product"]
            product_id = product["product_id"]
            if number(identity["cost"]) is None:
                raise CatalogError("cost_missing", "规格成本缺失或无效")
            if product_id not in plans:
                product, additions = await verified_specs(product)
                for sku in product["skus"]:
                    if sku["is_active"]:
                        target_from_row({"productId": product["source_id"], "specId": sku["source_spec_id"]})
                plans[product_id] = await prepare_archive(db, product, root)
                updates.extend(additions)
            item_id, sku_id = (str(line.get(k) or "") for k in ("numIid", "skuId"))
            code = identity["sku_code"]
            platform_sku = await kuaimai_orders.unique_shop_sku(
                item_id, sku_id, store.kuaimai_shop_id, raw.get("source"), product["product_code"], code,
            )
            if any(str(platform_sku.get(key) or "0") != "0" for key in ("sysItemId", "sysSkuId")):
                raise CustomException(msg="店铺商品已有其他档案匹配，请人工核对")
            line_id = str(line.get("id") or "")
            if not line_id or line_id in targets:
                raise CustomException(msg="快麦销售子单标识缺失或重复")
            targets[line_id] = (product_id, code, item_id, sku_id)
        if not plans:
            return
        if updates:
            # 商品中心创建档案使用独立会话。先让它能读取已核实的标识，不提交订单事务。
            async with async_db_session() as library_db, library_db.begin():
                await batch_fill_source_spec_ids(library_db, updates)
        await _publish_and_match(db, redis, sid, plans, targets, store.kuaimai_shop_id)
        row.reason = "快麦建档、1688 映射和销售子单匹配已确认，等待采购校验"
    except (CatalogError, CustomException) as exc:
        row.state = "paused"
        row.reason = (exc.message if isinstance(exc, CatalogError) else exc.msg)[:256]
        row.validation = {"ok": False, "code": exc.code} if isinstance(exc, CatalogError) else None
    else:
        row.state, row.validation = "pending", None
    row.checked_at, row.notification = None, None
    await db.flush()


async def _publish_and_match(db, redis, sid, plans, targets, shop_id):
    service = ProductArchiveService(AuthSchema(), db, redis)
    published = {}
    for product_id, data in plans.items():
        record = await service.create(data)
        if record.get("mapping_state") != "success":
            raise CustomException(msg="快麦档案或 1688 映射结果待确认，请核对后再处理")
        links = {link["sku_outer_id"]: link for link in record["sku_links"] if link.get("mapping_id")}
        published[product_id] = (str(record["sys_item_id"]), links)
    expected, requested = {}, {}
    for line_id, (product_id, code, item_id, sku_id) in targets.items():
        sys_item, links = published[product_id]
        sys_sku = str(links.get(code, {}).get("sys_sku_id") or "")
        if not sys_sku.isdigit() or int(sys_sku) <= 0:
            raise CustomException(msg="1688 映射未回传快麦规格身份，暂停匹配")
        expected[line_id] = (sys_item, sys_sku, item_id, sku_id)
        target = requested.setdefault((item_id, sku_id), (sys_item, sys_sku))
        if target != (sys_item, sys_sku):
            raise CustomException(msg="一个平台规格对应多个快麦规格，请人工核对")
    for item_id, sku_id in requested:
        await kuaimai_orders.request_sku_match(item_id, sku_id)
    for delay in (0, 2, 5):
        if delay:
            await asyncio.sleep(delay)
        raw = await kuaimai_orders.detail(sid)
        actual = {str(line.get("id") or ""): tuple(str(line.get(key) or "") for key in
                  ("itemSysId", "skuSysId", "numIid", "skuId")) for line in raw.get("orders") or []}
        if str(raw.get("userId") or "") != shop_id:
            break
        if all(actual.get(line_id) == value for line_id, value in expected.items()):
            return
    raise CustomException(msg="快麦未确认原销售子单匹配到目标规格，请人工处理")
