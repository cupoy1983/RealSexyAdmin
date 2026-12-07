import re

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.crud import ItemCRUD
from app.plugin.module_product.mapping.model import SourceModel

from .config import capture_settings
from .pool_model import CapturedProduct
from .service import CaptureServiceUnavailable, canonical_offer_url, current_product, job_result


async def categories(db):
    schema = capture_settings().CAPTURE_SELECTION_SCHEMA
    if schema and not re.fullmatch(r"[A-Za-z0-9_]+", schema):
        raise CustomException(msg="选品类目数据库配置不正确")
    table = f"`{schema}`.selection_category" if schema else "selection_category"
    try:
        rows = (await db.execute(text(
            f"SELECT id, parent_id, code, name, status, is_deleted FROM {table}"
        ))).mappings().all()
    except SQLAlchemyError as exc:
        raise CustomException(msg="无法读取亚马逊选品类目，请检查选品类目数据库配置") from exc
    by_id = {row["id"]: row for row in rows if not row["is_deleted"]}
    parent_ids = {row["parent_id"] for row in by_id.values()}
    options = []
    for row in by_id.values():
        if row["id"] in parent_ids:
            continue
        chain, visited = [], set()
        current = row
        while current and current["status"] == 0 and current["id"] not in visited:
            visited.add(current["id"])
            chain.append(current["name"])
            if current["parent_id"] is None:
                options.append({"code": row["code"], "name": " / ".join(reversed(chain))})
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


async def save_product(auth, db, *, url, category_code=None, task_id=None):
    canonical = canonical_offer_url(url)
    source_id = canonical.rsplit("/", 1)[1].removesuffix(".html")
    formal = await formal_product(auth, db, source_id)
    if formal:
        source, item = formal
        return {"id": source.id, "code": item.outer_id, "title": item.title, "source_url": canonical,
                "from_pool": False}
    existing = select(CapturedProduct).where(CapturedProduct.source_id == source_id)
    row = await db.scalar(existing)
    if row is not None:
        return product_data(row)
    if not category_code or category_code not in {option["code"] for option in await categories(db)}:
        raise CustomException(msg="请选择已启用的亚马逊末级类目")
    try:
        snapshot = await job_result(task_id) if task_id else (await current_product("1688", canonical))["result"]
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg="暂时无法读取 Collector 采集结果") from exc
    if not isinstance(snapshot, dict) or str(snapshot.get("source_id")) != source_id:
        raise CustomException(msg="没有找到对应的 1688 采集结果")
    title = str(snapshot.get("title") or "").strip()
    if not title:
        raise CustomException(msg="采集结果缺少商品名称")
    sequence = (await db.scalar(select(func.max(CapturedProduct.sequence)).where(
        CapturedProduct.category_code == category_code
    )) or 0) + 1
    code = f"collect-{category_code.upper()}-{sequence:04d}"
    snapshot = dict(snapshot)
    sku = dict(snapshot.get("sku") or {})
    variants = sku.get("variants") or [{}]
    sku["variants"] = [
        {**variant, "sku_code": f"{code}-{ordinal:02d}"}
        for ordinal, variant in enumerate(variants, start=1)
    ]
    snapshot["sku"] = sku
    row = CapturedProduct(source_id=source_id, source_url=canonical, title=title[:256],
                          category_code=category_code, sequence=sequence, code=code, snapshot=snapshot)
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        row = await db.scalar(existing.with_for_update())
        if row is None:
            raise CustomException(msg="同类目正在同时取号，请重试保存") from exc
    return product_data(row)
