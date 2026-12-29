import math

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.model import ItemModel
from app.plugin.module_product.archive.schema import ItemCreateSchema
from app.plugin.module_product.capture.pool_model import CapturedProduct, CapturedSku, ProductCategoryReview
from app.plugin.module_product.capture.pool_service import (
    capture_image as _image,
)
from app.plugin.module_product.capture.pool_service import (
    capture_spec_image as _spec_image,
)
from app.plugin.module_product.capture.pool_service import (
    categories,
    next_pool_code,
    product_data,
)
from app.plugin.module_product.mapping.model import SourceModel

from .category_review import resolve
from .identity import claim_codes, sku_cost


class VariantEdit(BaseModel):
    code: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=256)
    new_code: str | None = Field(default=None, min_length=1, max_length=50)
    weight: float | None = Field(ge=0, allow_inf_nan=False)


class ProductEdit(BaseModel):
    new_code: str | None = Field(default=None, min_length=1, max_length=64)
    category_code: str | None = Field(default=None, min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=256)
    variants: list[VariantEdit] = Field(min_length=1, max_length=1000)


class ProductTransfer(BaseModel):
    seller_cat_cid: int
    sku_codes: list[str] = Field(min_length=1, max_length=100)


def _number(value):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _variants(row):
    return (row.snapshot.get("sku") or {}).get("variants") or []


def _weight(record):
    weight = _number(record.get("weight_raw"))
    unit = str(record.get("weight_unit") or "kg").strip().lower()
    if not weight or unit not in {"kg", "g"}:
        return None
    return round(weight / 1000 if unit == "g" else weight, 3)


def _variant_view(snapshot, variant):
    sku = snapshot.get("sku") or {}
    spec = variant.get("spec_key") or ""

    return {
        "code": variant["sku_code"],
        "name": variant.get("library_name") or spec or "默认",
        "cost": _number(sku_cost(variant.get("price"), snapshot)),
        "weight": variant.get("library_weight", _weight(variant)),
        "image": _spec_image(sku, spec),
    }


def _summary(row, linked, review):
    pics = row.snapshot.get("images") or []
    return {
        **product_data(row),
        "category_code": row.category_code,
        "variant_count": len(_variants(row)),
        "image": _image(pics[0]) if pics else None,
        "linked": linked,
        "code_sync_status": row.code_sync_status,
        "code_sync_error": row.code_sync_error,
        "category_abnormal": bool(review and review.state == "abnormal"),
        "category_reviewed": bool(review and review.review_complete),
        "category_review_reason": review.reason if review else None,
        "category_review_resolution": review.resolution if review else None,
    }


async def list_products(db, *, keyword, category_id, page, page_size, abnormal_only=False):
    filters = [CapturedProduct.is_deleted.is_(False)]
    if abnormal_only:
        filters.append(select(ProductCategoryReview.product_id).where(
            ProductCategoryReview.product_id == CapturedProduct.id, ProductCategoryReview.state == "abnormal",
        ).exists())
    if keyword:
        filters.append(or_(
            CapturedProduct.title.contains(keyword, autoescape=True),
            CapturedProduct.code.icontains(keyword, autoescape=True),
            CapturedProduct.source_id == keyword,
        ))
    if category_id is not None:
        codes = [
            cat["code"] for cat in await categories(db, include_path=True)
            if any(node["id"] == category_id for node in cat["path"])
        ]
        filters.append(CapturedProduct.category_code.in_(codes))
    query = select(CapturedProduct).where(*filters)
    total = await db.scalar(select(func.count()).select_from(CapturedProduct).where(*filters))
    rows = (await db.scalars(query.order_by(CapturedProduct.id.desc()).offset(
        (page - 1) * page_size
    ).limit(page_size))).all()
    linked = set(await db.scalars(
        select(SourceModel.product_id).join(ItemModel, ItemModel.sys_item_id == SourceModel.sys_item_id).where(
            SourceModel.product_id.in_([row.source_id for row in rows]),
            ItemModel.is_deleted.is_(False), ItemModel.status == 0, ItemModel.active_status == 1,
        )
    )) if rows else set()
    reviews = {review.product_id: review for review in await db.scalars(select(ProductCategoryReview).where(
        ProductCategoryReview.product_id.in_([row.id for row in rows]),
    ))} if rows else {}
    return {"items": [_summary(row, row.source_id in linked, reviews.get(row.id)) for row in rows], "total": total}


async def get_product(db, identifier, *, lock=False):
    query = select(CapturedProduct).where(
        CapturedProduct.id == identifier, CapturedProduct.is_deleted.is_(False),
    )
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise CustomException(msg="产品库商品不存在或已删除，请刷新列表")
    return row


async def detail(db, identifier):
    row = await get_product(db, identifier)
    return {
        "code": row.code,
        "title": row.title,
        "category_code": row.category_code,
        "variants": [_variant_view(row.snapshot, variant) for variant in _variants(row)],
    }


async def edit_product(db, identifier, data):
    row = await get_product(db, identifier, lock=True)
    stored = _variants(row)
    edits = {variant.code: variant for variant in data.variants}
    title = data.title.strip()
    if not title or any(not variant.name.strip() for variant in data.variants):
        raise CustomException(msg="商品名称和规格名称不能为空")
    if len(edits) != len(data.variants) or edits.keys() != {variant["sku_code"] for variant in stored}:
        raise CustomException(msg="产品库规格已变化，请刷新后再编辑")
    updated = []
    for variant in stored:
        edit = edits[variant["sku_code"]]
        updated.append({
            **variant, "library_name": edit.name.strip(),
            "library_weight": edit.weight,
        })
    category = data.category_code or row.category_code
    category_changed = category != row.category_code
    code, sequence = row.code, row.sequence
    path = row.category_path
    if category_changed:
        paths = {cat["code"]: cat.get("path") for cat in await categories(db, include_path=True)}
        if category not in paths:
            raise CustomException(msg="请选择已启用的末级采集类目")
        sequence, code = await next_pool_code(db, category)
        path = paths[category]
    if data.new_code and data.new_code.strip() != row.code:
        code = data.new_code.strip()
    by_code = {s.sku_code: s for s in await db.scalars(select(CapturedSku).where(
        CapturedSku.product_id == row.id).with_for_update())}
    if by_code.keys() != edits.keys():
        raise CustomException(msg="规格索引与商品不一致，请核对迁移")
    targets = [(code, None)]
    for variant in updated:
        old = variant["sku_code"]
        supplied = edits[old].new_code
        if supplied and supplied.strip() != old:
            variant["sku_code"] = supplied.strip()
        elif code != row.code and old.startswith(row.code + "-"):
            variant["sku_code"] = code + old[len(row.code):]
        targets.append((variant["sku_code"], by_code[old].id))
    changed = code != row.code or any(a["sku_code"] != b["sku_code"] for a, b in zip(stored, updated, strict=True))
    try:
        async with db.begin_nested():
            if changed:
                if row.code_sync_status in ("pending", "failed"):
                    raise CustomException(msg="请先完成上一次快麦改码同步")
                await claim_codes(db, row, targets)
                linked = await db.scalar(select(SourceModel.id).where(SourceModel.product_id == row.source_id))
                row.code_sync_status = "pending" if linked or row.code_sync_status == "synced" else "not_linked"
                row.code_sync_error = None
            for old, variant in zip(stored, updated, strict=True):
                sku = by_code[old["sku_code"]]
                sku.sku_code, sku.sku_name = variant["sku_code"], variant["library_name"]
                sku.weight_kg = variant["library_weight"]
            row.category_code, row.sequence, row.code = category, sequence, code
            if category_changed:
                row.category_revision += 1
                await resolve(db, row.id, "运营已变更类目")
            row.category_path = path
            row.title = title
            row.snapshot = {**row.snapshot, "sku": {**row.snapshot["sku"], "variants": updated}}
            await db.flush()
    except IntegrityError as exc:
        raise CustomException(msg="库内编码冲突，请刷新后重试") from exc
    return {**product_data(row), "code_sync_status": row.code_sync_status}


async def delete_product(db, identifier):
    row = await get_product(db, identifier, lock=True)
    if row.code_sync_status in ("pending", "failed"):
        raise CustomException(msg="请先完成快麦改码同步")
    row.is_deleted = True


def transfer_data(row, selection):
    if row.code_sync_status in ("failed", "pending") or not row.is_active:
        raise CustomException(msg="商品已停用或编码尚未同步")
    variants = _variants(row)
    codes = set(selection.sku_codes)
    if len(codes) != len(selection.sku_codes) or not codes <= {variant["sku_code"] for variant in variants}:
        raise CustomException(msg="所选规格重复或已失效，请刷新后重新选择")
    selected = []
    for variant in variants:
        if variant["sku_code"] not in codes:
            continue
        view = _variant_view(row.snapshot, variant)
        selected.append({
            "properties_name": view["name"], "source_sku_id": str(variant.get("source_sku_id") or ""),
            "source_spec_name": variant.get("spec_key") or "默认", "sku_pic_path": view["image"],
            "purchase_price": view["cost"], "weight": view["weight"],
        })
    if len(row.title) > 128:
        raise CustomException(msg="商品名称超过快麦的 128 个字符，请先在产品库缩短名称")
    pics = row.snapshot.get("images") or []
    costs = [variant["purchase_price"] for variant in selected if variant["purchase_price"] is not None]
    try:
        data = ItemCreateSchema(
            seller_cat_cid=selection.seller_cat_cid, title=row.title, source_url=row.source_url,
            source_title=row.snapshot.get("title"),
            auto_mapping=False, pic_path=_image(pics[0]) if pics else None,
            purchase_price=max(costs, default=None), weight=_weight(row.snapshot),
            skus=selected,
        )
        data._library_codes = (row.code, [v["sku_code"] for v in variants if v["sku_code"] in codes])
        return data
    except ValidationError as exc:
        raise CustomException(msg="产品资料不符合快麦要求，请核对选择的规格和图片") from exc
