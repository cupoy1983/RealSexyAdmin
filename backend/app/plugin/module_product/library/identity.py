"""产品库编码的归属只追加。快麦档案和快照均不作为历史编码索引。"""

from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.core.exceptions import CustomException

from ..capture.pool_model import CapturedSku, CodeOwner
from ..capture.pool_service import capture_spec_image


def source_key(value):
    value = str(value or "").strip()
    return value if value and value != "0" else None


def decimal_value(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def sku_cost(price, snapshot):
    """保留规格正价，零价或空价取同一商品最高有效阶梯单价。"""
    value = decimal_value(price)
    if value:
        return value
    if value is None and price is not None and str(price).strip():
        return None
    tiers = snapshot.get("price_tiers") or []
    prices = (decimal_value(t.get("price")) for t in tiers if isinstance(t, dict))
    return max((p for p in prices if p), default=None)


def weight(record):
    if "library_weight" in record:
        return decimal_value(record["library_weight"])
    value = decimal_value(record.get("weight_raw"))
    unit = str(record.get("weight_unit") or "kg").lower().strip()
    if value and unit in {"kg", "g"}:
        return value / (1000 if unit == "g" else 1)
    return None


def sku_values(snapshot, row, index):
    sku = snapshot["sku"]
    name = row.get("spec_key") or "默认"
    return dict(
        sku_code=row["sku_code"],
        source_sku_id=source_key(row.get("source_sku_id")),
        source_spec_id=source_key(row.get("source_spec_id") or row.get("specId")),
        source_spec_name=name,
        sku_name=(row.get("library_name") or name)[:256],
        image_url=capture_spec_image(sku, name) or row.get("image"),
        weight_kg=weight(row),
        original_price=sku_cost(row.get("price"), snapshot),
        sort_order=index,
        is_active=row.get("is_active", True),
    )


async def register_product(db, product):
    sku = product.snapshot["sku"]
    rows = [CapturedSku(product_id=product.id, **sku_values(product.snapshot, raw, i)) for i, raw in enumerate(sku["variants"], 1)]
    db.add_all(rows)
    await db.flush()
    await claim_codes(db, product, [(product.code, None), *((s.sku_code, s.id) for s in rows)])


async def claim_codes(db, product, targets):
    """调用方持有商品行锁。主键唯一约束兜住不同商品并发取号。"""
    if len({code.casefold() for code, _ in targets}) != len(targets):
        raise CustomException(msg="商品或规格编码重复")
    from ..archive.model import ItemModel, ItemSkuModel

    codes = [code for code, _ in targets]
    existing = {o.code: o for o in await db.scalars(select(CodeOwner).where(
        CodeOwner.owner_type == "library", CodeOwner.code.in_(codes),
    ))}
    new = set(codes) - existing.keys()
    if new and (await db.scalar(select(ItemModel.id).where(ItemModel.outer_id.in_(new))) or await db.scalar(select(ItemSkuModel.id).where(ItemSkuModel.sku_outer_id.in_(new)))):
        raise CustomException(msg="编码已由快麦档案使用")
    for code, sku_id in targets:
        owner = existing.get(code)
        if owner is None:
            if not code or len(code) > (50 if sku_id else 64):
                raise CustomException(msg="商品编码限 64 字符，规格编码限 50 字符")
            db.add(CodeOwner(owner_type="library", code=code, product_id=product.id, sku_id=sku_id))
        elif (owner.product_id, owner.sku_id) != (product.id, sku_id):
            raise CustomException(msg="编码已被其他商品或规格使用，包括历史编码")
    await db.flush()


async def detect_archive_drift(db, masters, variants):
    """外部改码经快麦同步进入本库时，避免订单继续使用尚未核对的关联。"""
    from ..capture.pool_model import CapturedProduct
    from ..mapping.model import SourceModel

    pairs = (
        await db.execute(
            select(CapturedProduct, SourceModel).join(SourceModel, SourceModel.product_id == CapturedProduct.source_id).where(SourceModel.sys_item_id.in_(list(masters))).with_for_update()
        )
    ).all()
    if not pairs:
        return
    skus = {s.sku_code: s for s in await db.scalars(select(CapturedSku).where(CapturedSku.product_id.in_([p.id for p, _ in pairs])))}
    for product, source in pairs:
        if product.code_sync_status in ("pending", "failed"):
            continue
        valid = masters[source.sys_item_id] == product.code and bool(source.sku_links)
        for link in source.sku_links or []:
            sku = skus.get(link.get("sku_outer_id"))
            if (
                not sku
                or sku.product_id != product.id
                or (link.get("product_sku_id") and link["product_sku_id"] != sku.id)
                or (source_key(link.get("source_sku_id")) and source_key(link["source_sku_id"]) != sku.source_sku_id)
            ):
                valid = False
                break
            remote = variants.get(source.sys_item_id, {})
            remote_id = source_key(link.get("sys_sku_id"))
            if (remote_id and remote.get(int(remote_id)) != sku.sku_code) or sku.sku_code not in remote.values():
                valid = False
                break
        if not valid:
            product.code_sync_status = "pending"
            product.code_sync_error = "快麦与产品库编码或规格关联不一致，请核对"
