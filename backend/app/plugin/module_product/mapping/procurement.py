"""采购读取商品中心既有身份与成本，本地关系保存在采集规格同一快照内。"""
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.local_delivery import sku_key
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SkuDeliveryModel
from app.plugin.module_product.capture.pool_model import CapturedProduct
from app.plugin.module_product.library.query_service import get_by_sku_code

from .model import MirrorModel, MirrorStateModel


class CatalogError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def number(value):
    try:
        value = Decimal(str(value))
        return value if value.is_finite() and value >= 0 else None
    except (ValueError, InvalidOperation):
        return None


def target_from_row(row):
    offer, spec = str(row.get("productId") or ""), str(row.get("specId") or "")
    if not offer.isdigit() or not 0 < int(offer) <= 9223372036854775807 or not spec or len(spec) > 128 or row.get("_pending"):
        raise CatalogError("mapping_invalid", "采购映射缺少可靠的 1688 规格，或正在等待确认")
    if row.get("mappingMultiple") not in (None, "", 1, "1", 1.0):
        raise CatalogError("mapping_multiple", "采购映射含数量换算，第一期转人工处理")
    return {"offer_id": offer, "spec_id": spec, "source_sku_id": str(row.get("skuId") or "")}


class ProcurementCatalog:
    def __init__(self, db, *, lock=True):
        self.db = db
        self.lock = lock

    def _query(self, statement):
        return statement.with_for_update().execution_options(populate_existing=True) if self.lock else statement

    async def identity(self, line):
        code = str(line.get("sysOuterId") or line.get("outerId") or "")
        try:
            product = await get_by_sku_code(self.db, code, lock=self.lock) if code else None
        except CustomException as exc:
            raise CatalogError("identity_conflict", exc.msg) from None
        if product and not product["auto_purchase_allowed"]:
            raise CatalogError("product_unavailable", "产品库规格停用或改码待核验，暂停采购")
        variant = next((s for s in product["skus"] if s["product_sku_id"] == product["matched_sku_id"]), None) if product else None
        query = select(ItemModel, ItemSkuModel).join(ItemSkuModel, ItemSkuModel.item_id == ItemModel.id).where(ItemModel.is_deleted.is_(False))
        def positive(value):
            return str(value or "").isdigit() and int(value) > 0
        ids = positive(line.get("itemSysId")) and positive(line.get("skuSysId"))
        if ids:
            query = query.where(ItemModel.sys_item_id == int(line["itemSysId"]), ItemSkuModel.sys_sku_id == int(line["skuSysId"]))
        elif code:
            query = query.where(ItemSkuModel.sku_outer_id == (variant["sku_code"] if variant else code))
        else:
            raise CatalogError("identity_missing", "缺少商品规格身份")
        matches = (await self.db.execute(self._query(query))).all()
        pools = []
        if not ids and code and not product and not matches:
            # 采集池编码按商品中心的 code-序号生成，仅在对应商品中精确匹配，不按名称猜。
            pool = await self.db.scalar(self._query(select(CapturedProduct).where(CapturedProduct.code == code.rsplit("-", 1)[0])))
            if pool:
                pools = [(pool, v) for v in (pool.snapshot.get("sku") or {}).get("variants", []) if v.get("sku_code") == code]
        if len(matches) > 1 or (not matches and not variant and len(pools) != 1):
            raise CatalogError("identity_ambiguous", "商品规格不存在或编码不唯一，请先维护商品中心映射")
        if matches:
            item, sku = matches[0]
            if variant and sku.sku_outer_id != variant["sku_code"]:
                raise CatalogError("identity_conflict", "订单规格与产品库当前档案不一致")
            if item.status != 0 or not item.active_status or not sku.active_status:
                raise CatalogError("item_disabled", "商品或规格已停用")
            setting = await self.db.get(SkuDeliveryModel, sku_key(item, sku), with_for_update=self.lock, populate_existing=self.lock)
            return {"kind": "kuaimai", "item": item, "sku": sku, "sku_code": sku.sku_outer_id,
                    "mode": "self" if setting and setting.delivery_mode == "self" else "dropship", "cost": sku.purchase_price}
        if variant:
            return {"kind": "library", "sku_code": variant["sku_code"], "mode": "dropship",
                    "cost": variant["original_price"], "product": product, "variant": variant}
        pool, variant = pools[0]
        if pool.snapshot.get("currency") != "CNY":
            raise CatalogError("currency_unknown", "本地采集规格币种不是人民币或尚未确认")
        return {"kind": "pool", "pool": pool, "variant": variant, "sku_code": code,
                "mode": "dropship", "cost": variant.get("price")}

    async def target(self, key):
        if key.startswith("mirror:"):
            state = await self.db.get(MirrorStateModel, 1)
            if state is None or state.last_success_at is None:
                raise CatalogError("mirror_missing", "快麦映射副本未初始化，请先同步映射")
            row = await self.db.get(MirrorModel, key[7:], with_for_update=self.lock, populate_existing=self.lock)
            if row is None:
                raise CatalogError("mapping_missing", "采购映射已不存在，请重新绑定")
            return target_from_row(row.payload)
        if key.startswith("pool:"):
            parts = key.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                row = await self.db.get(CapturedProduct, int(parts[1]), with_for_update=self.lock, populate_existing=self.lock)
                variants = [v for v in (row.snapshot.get("sku") or {}).get("variants", []) if v.get("sku_code") == parts[2]] if row else []
                if len(variants) == 1:
                    v = variants[0]
                    return target_from_row({"productId": row.source_id, "specId": v.get("source_spec_id") or v.get("spec_id"), "skuId": v.get("source_sku_id")})
        raise CatalogError("mapping_missing", "采购映射目标无效，请从商品中心已采集的规格重新选择")

    async def resolve(self, line):
        identity = await self.identity(line)
        if identity["mode"] != "dropship":
            raise CatalogError("self_fulfilled", "规格已标为自发，无需采购")
        cost = number(identity["cost"])
        if cost is None:
            raise CatalogError("cost_missing", "规格成本缺失或无效")
        if identity["kind"] == "kuaimai":
            state = await self.db.get(MirrorStateModel, 1)
            if state is None or state.last_success_at is None:
                raise CatalogError("mirror_missing", "快麦映射副本未初始化，请先同步映射")
            item, sku = identity["item"], identity["sku"]
            rows = (await self.db.scalars(self._query(select(MirrorModel).where(MirrorModel.sys_item_id == str(item.sys_item_id))))).all()
            candidates = []
            for row in rows:
                p = row.payload
                match = str(p.get("sysSkuId") or "") == str(sku.sys_sku_id) if sku.sys_sku_id and str(p.get("sysSkuId") or "") not in ("", "0") else p.get("skuOuterId") == sku.sku_outer_id
                if match:
                    candidates.append(target_from_row(p))
            if len(candidates) != 1:
                raise CatalogError("mapping_ambiguous", "规格缺少唯一有效的 1688 采购映射")
            target = candidates[0]
        elif identity["kind"] == "library":
            product, variant = identity["product"], identity["variant"]
            if not variant["source_spec_id"] or not variant["source_sku_id"]:
                raise CatalogError("mapping_missing", "产品库缺少已核验的 1688 规格标识")
            target = target_from_row({"productId": product["source_id"], "specId": variant["source_spec_id"],
                                      "skuId": variant["source_sku_id"]})
        else:
            mapping = identity["variant"].get("procurement") or {}
            target = await self.target(str(mapping.get("target_key") or ""))
            if (target["offer_id"], target["spec_id"]) != (mapping.get("offer_id"), mapping.get("spec_id")):
                raise CatalogError("mapping_changed", "已绑定来源规格发生变化，请重新确认映射")
        return {"sku_code": identity["sku_code"], "cost_price": cost, **target}

    async def targets(self, offer_id):
        result = []
        for row in (await self.db.scalars(select(MirrorModel).where(MirrorModel.product_id == offer_id))).all():
            try:
                target = target_from_row(row.payload)
                result.append({"key": "mirror:"+row.id, "label": row.payload.get("specName") or target["spec_id"], **target})
            except CatalogError:
                continue
        pool = await self.db.scalar(select(CapturedProduct).where(CapturedProduct.source_id == offer_id))
        if pool:
            for v in (pool.snapshot.get("sku") or {}).get("variants", []):
                try:
                    target = target_from_row({"productId": offer_id, "specId": v.get("source_spec_id") or v.get("spec_id"), "skuId": v.get("source_sku_id")})
                    if v.get("sku_code"):
                        result.append({"key": f"pool:{pool.id}:{v['sku_code']}", "label": v.get("spec_key") or target["spec_id"], **target})
                except CatalogError:
                    continue
        return result

    async def local_rows(self, page, size):
        products = (await self.db.scalars(select(CapturedProduct).order_by(CapturedProduct.id).offset((page-1)*size).limit(size))).all()
        result = []
        for p in products:
            for v in (p.snapshot.get("sku") or {}).get("variants", []):
                result.append({"product_id": p.id, "product_code": p.code, "source_id": p.source_id, "sku_code": v.get("sku_code"),
                               "spec_name": v.get("spec_key") or "默认", "cost_price": v.get("price"), "delivery_mode": v.get("delivery_mode", "unset"),
                               "procurement": v.get("procurement")})
        return result

    async def save_local(self, data):
        row = await self.db.get(CapturedProduct, data.product_id, with_for_update=True, populate_existing=True)
        if row is None:
            raise CustomException(msg="本地采集商品不存在")
        snapshot = deepcopy(row.snapshot)
        variants = [v for v in (snapshot.get("sku") or {}).get("variants", []) if v.get("sku_code") == data.sku_code]
        if len(variants) != 1:
            raise CustomException(msg="本地采集规格不存在或不唯一")
        variant = variants[0]
        if data.target_key:
            try:
                target = await self.target(data.target_key)
            except CatalogError as exc:
                raise CustomException(msg=exc.message) from None
            variant["procurement"] = {"target_key": data.target_key, **target}
        else:
            variant.pop("procurement", None)
        variant["delivery_mode"] = data.delivery_mode
        variant["price"] = str(data.cost_price) if data.cost_price is not None else None
        row.snapshot = snapshot
        await self.db.flush()
