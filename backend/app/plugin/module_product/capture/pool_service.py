import re
from collections import Counter

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.crud import ItemCRUD
from app.plugin.module_product.mapping.model import SourceModel
from app.plugin.module_selection.category.model import CategoryModel

from .pool_model import CapturedProduct
from .service import CaptureServiceUnavailable, canonical_offer_url, current_product, job_result


def capture_image(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("//"):
        value = f"https:{value}"
    return value if value.startswith(("https://", "http://")) else None


def capture_spec_image(sku, spec):
    parts = [part.strip() for part in re.split("[>;]", spec.replace("&gt;", ">"))]
    properties = sku.get("properties") or []
    if len(parts) != len(properties):
        return None
    images = {
        image
        for part, prop in zip(parts, properties, strict=True)
        for value in prop.get("values") or []
        if any(str(value[key]).strip() == part for key in ("name", "label", "vid") if value.get(key) is not None)
        if (image := capture_image(value.get("imageUrl")))
    }
    return next(iter(images)) if len(images) == 1 else None


async def categories(db, *, include_path=False):
    try:
        rows = (await db.execute(select(
            CategoryModel.id, CategoryModel.parent_id, CategoryModel.code,
            CategoryModel.name, CategoryModel.status,
        ).where(CategoryModel.is_deleted.is_(False)))).mappings().all()
    except SQLAlchemyError as exc:
        raise CustomException(msg="无法读取采集类目，请检查选品模块数据库迁移") from exc
    by_id = {row["id"]: row for row in rows}
    parent_ids = {row["parent_id"] for row in by_id.values()}
    options = []
    for row in by_id.values():
        if row["id"] in parent_ids:
            continue
        chain, visited = [], set()
        current = row
        while current and current["status"] == 0 and current["id"] not in visited:
            visited.add(current["id"])
            chain.append(current)
            if current["parent_id"] is None:
                path = [{"id": node["id"], "name": node["name"], "code": node["code"]} for node in reversed(chain)]
                option = {"code": row["code"], "name": " / ".join(node["name"] for node in path)}
                options.append({**option, "path": path} if include_path else option)
                break
            current = by_id.get(current["parent_id"])
    return sorted(options, key=lambda option: option["name"])


def product_data(row):
    return {"id": row.id, "code": row.code, "title": row.title, "source_url": row.source_url, "from_pool": True}


async def formal_product(auth, db, source_id):
    sources = (await db.scalars(select(SourceModel).where(SourceModel.product_id == source_id))).all()
    if not sources:
        return None
    items = await ItemCRUD(auth, db).get_list(search={
        "sys_item_id": ("in", [row.sys_item_id for row in sources]), "active_status": 1,
    })
    by_id = {item.sys_item_id: item for item in items}
    matches = [(row, by_id[row.sys_item_id]) for row in sources if row.sys_item_id in by_id]
    if len(matches) > 1:
        raise CustomException(msg="该链接关联多个快麦商品，请先核对正式商品档案")
    if not matches:
        raise CustomException(msg="该链接已有快麦来源关联，请核对正式商品是否启用或可访问")
    return matches[0]


def _retain_variants(variants, selections):
    def key(sku_id, name):
        return ("id", str(sku_id)) if sku_id else ("name", name or "默认")

    keys = [key(row.get("source_sku_id"), row.get("spec_key")) for row in variants]
    selected = {key(row.get("source_sku_id"), row["source_spec_name"]): row for row in selections}
    counts = Counter(keys)
    if not selected or len(selected) != len(selections) or any(counts[k] != 1 for k in selected):
        raise CustomException(msg="所选规格已变化或无法唯一匹配，请重新采集后确认")
    retained = []
    for row, variant_key in zip(variants, keys, strict=True):
        edit = selected.get(variant_key)
        if edit is None:
            continue
        # 原始规格名仍用于来源匹配、规格图和库存刷新。
        variant = dict(row)
        if edit.get("name"):
            variant["library_name"] = edit["name"]
        if "weight" in edit:
            variant["library_weight"] = edit["weight"]
        retained.append(variant)
    return retained


POOL_CODE_PREFIX = "SXY-"


async def next_pool_code(db, category_code):
    sequence = (await db.scalar(select(func.max(CapturedProduct.sequence)).where(
        CapturedProduct.category_code == category_code
    )) or 0) + 1
    code = f"{POOL_CODE_PREFIX}{category_code.upper()}{sequence:04d}"
    from .pool_model import CodeOwner
    while await db.scalar(select(CodeOwner.code).where(
        (CodeOwner.code == code) | CodeOwner.code.startswith(code + "-", autoescape=True)
    )):
        sequence += 1
        code = f"{POOL_CODE_PREFIX}{category_code.upper()}{sequence:04d}"
    return sequence, code


async def save_product(auth, db, *, url, category_code=None, task_id=None, retained_skus=None, title=None, prepared_snapshot=None):
    canonical = canonical_offer_url(url)
    source_id = canonical.rsplit("/", 1)[1].removesuffix(".html")
    formal = await formal_product(auth, db, source_id)
    if formal:
        source, item = formal
        data = {"id": source.id, "code": item.outer_id, "title": item.title, "source_url": canonical,
                "from_pool": False}
        return {**data, "reused": True} if retained_skus is not None or prepared_snapshot is not None else data
    existing = select(CapturedProduct).where(CapturedProduct.source_id == source_id)
    row = await db.scalar(existing.with_for_update() if prepared_snapshot is not None else existing)
    if row is not None and (prepared_snapshot is None or not row.is_deleted):
        if row.is_deleted:
            row.is_deleted = False
        data = product_data(row)
        return {**data, "reused": True} if retained_skus is not None or prepared_snapshot is not None else data
    paths = {option["code"]: option.get("path") for option in await categories(db, include_path=True)}
    if not category_code or category_code not in paths:
        raise CustomException(msg="请选择已启用的末级采集类目")
    try:
        snapshot = prepared_snapshot
        if snapshot is None:
            snapshot = await job_result(task_id) if task_id else (await current_product("1688", canonical))["result"]
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg="暂时无法读取 Collector 采集结果") from exc
    if not isinstance(snapshot, dict) or str(snapshot.get("source_id")) != source_id:
        raise CustomException(msg="没有找到对应的 1688 采集结果")
    title = title or str(snapshot.get("title") or "").strip()
    if not title:
        raise CustomException(msg="采集结果缺少商品名称")
    snapshot = dict(snapshot)
    sku = dict(snapshot.get("sku") or {})
    variants = sku.get("variants") or [{}]
    if retained_skus is not None:
        variants = _retain_variants(variants, retained_skus)
    from ..library.identity import register_product, sku_cost

    missing = [
        str(row.get("spec_key") or f"第 {index} 个规格")
        for index, row in enumerate(variants, 1) if sku_cost(row.get("price"), snapshot) is None
    ]
    if missing:
        raise CustomException(msg=f"1688 采集缺价：{'、'.join(missing[:5])}（共 {len(missing)} 个规格）"
                                  "没有有效 SKU 价格或可用阶梯价，请重新采集")
    if row is not None:
        return await restore_prepared_product(db,row,title,category_code,paths[category_code],snapshot,sku,variants)
    sequence, code = await next_pool_code(db, category_code)
    sku["variants"] = [
        {**variant, "sku_code": f"{code}-{ordinal:02d}"}
        for ordinal, variant in enumerate(variants, start=1)
    ]
    snapshot["sku"] = sku
    row = CapturedProduct(source_id=source_id, source_url=canonical, title=title[:256],
                          category_code=category_code, sequence=sequence, code=code, snapshot=snapshot, category_path=paths[category_code])
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
            await register_product(db, row)
    except IntegrityError as exc:
        row = await db.scalar(existing.with_for_update())
        if row is None:
            raise CustomException(msg="同类目正在同时取号，请重试保存") from exc
        if prepared_snapshot is not None:
            raise CustomException(msg="商品正在被其他任务保存，请刷新结果后重试") from exc
        row.is_deleted = False
        if retained_skus is not None:
            return {**product_data(row), "reused": True}
    return product_data(row)


async def restore_prepared_product(db, product, title, category_code, path, snapshot, sku, variants):
    from .pool_model import CapturedSku, CodeOwner
    from ..library.identity import claim_codes, sku_values

    previous = list(await db.scalars(select(CapturedSku).where(CapturedSku.product_id == product.id).with_for_update()))
    by_id = {row.source_sku_id: row for row in previous if row.source_sku_id}
    by_spec = {row.source_spec_id: row for row in previous if row.source_spec_id and not row.source_sku_id}
    owned_codes = set(await db.scalars(select(CodeOwner.code).where(
        CodeOwner.owner_type == "library", CodeOwner.product_id == product.id,
    )))
    for row in previous:
        owned_codes.add(row.sku_code)
        row.is_active = False
    next_ordinal = 1
    targets = [(product.code,None)]
    sku["variants"] = []
    snapshot["sku"] = sku
    for index, raw in enumerate(variants, 1):
        source_sku = str(raw.get("source_sku_id") or "")
        source_spec = str(raw.get("source_spec_id") or "")
        row = by_id.get(source_sku) if source_sku else by_spec.get(source_spec)
        if row is None and not source_sku and not source_spec:
            matches = [old for old in previous if not old.source_sku_id and not old.source_spec_id
                       and old.source_spec_name == (raw.get("spec_key") or "默认")]
            row = matches[0] if len(matches) == 1 else None
        if row is None:
            code = f"{product.code}-{next_ordinal:02d}"
            while code in owned_codes:
                next_ordinal += 1
                code = f"{product.code}-{next_ordinal:02d}"
            owned_codes.add(code)
        else:
            code = row.sku_code
        variant = {**raw,"sku_code":code,"is_active":True}
        sku["variants"].append(variant)
        values = sku_values(snapshot,variant,index)
        if row is None:
            row = CapturedSku(product_id=product.id,**values)
            db.add(row)
        else:
            for field,value in values.items():
                setattr(row,field,value)
        await db.flush()
        targets.append((code,row.id))
    old_category = product.category_code
    if old_category != category_code:
        product.sequence, _ = await next_pool_code(db,category_code)
        product.category_revision += 1
        from ..library.category_review import resolve
        await resolve(db, product.id, "重新入库时已变更类目")
    product.category_code = category_code
    product.category_path = path
    product.title = title[:256]
    product.snapshot = snapshot
    product.is_deleted = False
    await claim_codes(db,product,targets)
    return product_data(product)
