"""订单中心内部接口。事务由调用方管理，采购决策使用 lock=True。"""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import CustomException

from ..capture.pool_model import CapturedProduct, CapturedSku, CodeOwner
from ..mapping.model import SourceModel
from .identity import sku_cost, source_key, weight


async def _lookup(db, codes, *, by_sku, lock):
    result = dict.fromkeys(codes)
    if not result:
        return result
    stmt = select(CodeOwner).where(
        CodeOwner.owner_type == "library", CodeOwner.code.in_(list(result)),
        CodeOwner.sku_id.is_not(None) if by_sku else CodeOwner.sku_id.is_(None),
    )
    owners = {o.code: o for o in (await db.scalars(stmt)).all()}
    if not owners:
        return result
    ids = sorted({o.product_id for o in owners.values()})
    products = select(CapturedProduct).where(CapturedProduct.id.in_(ids)).order_by(CapturedProduct.id)
    variants = select(CapturedSku).where(CapturedSku.product_id.in_(ids)).order_by(CapturedSku.product_id, CapturedSku.sort_order, CapturedSku.id)
    if lock:
        products = products.with_for_update().execution_options(populate_existing=True)
        variants = variants.with_for_update().execution_options(populate_existing=True)
    rows = {p.id: p for p in await db.scalars(products)}
    groups = defaultdict(list)
    matched = {}
    for s in await db.scalars(variants):
        matched[s.id] = s
        groups[s.product_id].append(
            dict(
                product_sku_id=s.id,
                sku_code=s.sku_code,
                sku_name=s.sku_name,
                source_spec_name=s.source_spec_name,
                source_sku_id=s.source_sku_id,
                source_spec_id=s.source_spec_id,
                original_price=sku_cost(s.original_price, rows[s.product_id].snapshot),
                image_url=s.image_url,
                weight_kg=s.weight_kg,
                is_active=s.is_active,
            )
        )
    for code in result:
        owner = owners.get(code)
        if not owner:
            continue
        p = rows[owner.product_id]
        sku = matched.get(owner.sku_id)
        if by_sku and (sku is None or sku.product_id != p.id):
            raise CustomException(msg="规格归属异常，暂停自动采购")
        active = p.is_active and not p.is_deleted
        allowed = active and p.code_sync_status in ("not_linked", "synced") and (sku.is_active if sku else any(v["is_active"] for v in groups[p.id]))
        result[code] = dict(
            product_id=p.id,
            product_code=p.code,
            title=p.title,
            images=p.snapshot.get("images") or [],
            weight_kg=weight(p.snapshot),
            category_code=p.category_code,
            category_path=p.category_path or [],
            source_id=p.source_id,
            source_url=p.source_url,
            is_active=active,
            is_deleted=p.is_deleted,
            code_sync_status=p.code_sync_status,
            code_sync_error=p.code_sync_error,
            auto_purchase_allowed=allowed,
            matched_sku_id=owner.sku_id,
            historical_match=code != (sku.sku_code if sku else p.code),
            skus=groups[p.id],
        )
    return result


async def get_by_product_codes(db, product_codes, *, lock=False):
    return await _lookup(db, product_codes, by_sku=False, lock=lock)


async def get_by_sku_codes(db, sku_codes, *, lock=False):
    return await _lookup(db, sku_codes, by_sku=True, lock=lock)


async def get_by_product_code(db, product_code, *, lock=False):
    return (await get_by_product_codes(db, [product_code], lock=lock))[product_code]


async def get_by_sku_code(db, sku_code, *, lock=False):
    return (await get_by_sku_codes(db, [sku_code], lock=lock))[sku_code]


async def get_kuaimai_by_product_code(db, product_code, *, lock=False):
    from ..archive.code_ownership import lookup_kuaimai_code
    return await lookup_kuaimai_code(db, product_code, by_sku=False, lock=lock)


async def get_kuaimai_by_sku_code(db, sku_code, *, lock=False):
    from ..archive.code_ownership import lookup_kuaimai_code
    return await lookup_kuaimai_code(db, sku_code, by_sku=True, lock=lock)


async def batch_fill_source_spec_ids(db, items):
    """全批原子写入。重复提交相同值幂等，冲突时不覆盖。"""
    items = list(items)
    if not items:
        return {}
    ids = {i["product_sku_id"] for i in items}
    parent_ids = select(CapturedSku.product_id).where(CapturedSku.id.in_(ids))
    try:
        async with db.begin_nested():
            products = {p.id: p for p in await db.scalars(select(CapturedProduct).where(CapturedProduct.id.in_(parent_ids)).order_by(CapturedProduct.id).with_for_update())}
            skus = {s.id: s for s in await db.scalars(select(CapturedSku).where(CapturedSku.id.in_(ids)).order_by(CapturedSku.id).with_for_update().execution_options(populate_existing=True))}
            result = {}
            for item in items:
                sku = skus.get(item["product_sku_id"])
                sid, spec = source_key(item["source_sku_id"]), source_key(item["source_spec_id"])
                if not sku or not sid or not spec or len(spec) > 128:
                    raise CustomException(msg="规格不存在或来源标识无效")
                product = products[sku.product_id]
                if product.source_id != str(item["source_id"]) or sku.source_sku_id != sid:
                    raise CustomException(msg="1688 商品或规格标识不匹配")
                if sku.source_spec_id and sku.source_spec_id != spec:
                    raise CustomException(msg="已有 specId 与补充值冲突")
                sku.source_spec_id = spec
                result[sku.id] = spec
            for source in await db.scalars(select(SourceModel).where(SourceModel.product_id.in_([p.source_id for p in products.values()])).with_for_update()):
                links = []
                by_sid = {s.source_sku_id: s for s in skus.values() if products[s.product_id].source_id == source.product_id}
                for link in source.sku_links or []:
                    sku = by_sid.get(source_key(link.get("source_sku_id")))
                    if sku:
                        if source_key(link.get("spec_id")) not in (None, sku.source_spec_id):
                            raise CustomException(msg="来源关联的 specId 冲突")
                        link = {**link, "spec_id": sku.source_spec_id, "product_sku_id": sku.id}
                    links.append(link)
                source.sku_links = links
            await db.flush()
            return result
    except IntegrityError as exc:
        raise CustomException(msg="specId 已属于其他规格") from exc


async def fill_source_spec_id(db, *, product_sku_id, source_id, source_sku_id, source_spec_id):
    return (
        await batch_fill_source_spec_ids(
            db,
            [
                dict(
                    product_sku_id=product_sku_id,
                    source_id=source_id,
                    source_sku_id=source_sku_id,
                    source_spec_id=source_spec_id,
                )
            ],
        )
    )[product_sku_id]


async def require_purchase_sku(db, sku_code):
    """在订单中心提交采购决策的同一事务里复查，禁止用先前批量查询的结果放行。"""
    product = await get_by_sku_code(db, sku_code, lock=True)
    if not product:
        raise CustomException(msg="规格编码不存在，请人工核对")
    if not product["auto_purchase_allowed"]:
        raise CustomException(msg="商品或规格已停用，或快麦改码尚未核验，暂停自动采购")
    return product
