"""完整映射副本：日更与主动写入共用锁，平时查询不访问 CLI。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.core.logger import logger
from app.core.redis_crud import RedisCURD
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.infra.integration.kuaimai_client import is_item_not_found

from .model import MirrorModel, MirrorStateModel, SourceModel

FIELDS = {
    "id",
    "productId",
    "skuId",
    "specId",
    "images",
    "skuImage",
    "specName",
    "platformPrice",
    "outerId",
    "skuOuterId",
    "title",
    "propertiesName",
    "priceImport",
    "sysItemId",
    "sysSkuId",
    "mappingMultiple",
}


def clean(row):
    if not row.get("id") or not row.get("productId"):
        raise CustomException(msg="快麦映射记录缺少标识，本次同步未替换本地数据")
    result = {key: value for key, value in row.items() if key in FIELDS}
    for key in ("id", "productId", "skuId", "sysItemId", "sysSkuId"):
        if result.get(key) is not None:
            result[key] = str(result[key])
    return result


def model(row):
    value = clean(row)
    return MirrorModel(id=value["id"], product_id=value["productId"], sys_item_id=value.get("sysItemId") or None, payload=value)


@asynccontextmanager
async def write_lock(redis, key="product:mapping:mirror-write", expire=900, message="映射正在同步或保存，请稍后再试"):
    token = uuid4().hex
    if not await redis.set(key, token, nx=True, ex=expire):
        raise CustomException(msg=message)
    try:
        yield
    finally:
        await RedisCURD(redis).unlock(key, token)


async def status():
    async with async_db_session() as db:
        state = await db.get(MirrorStateModel, 1)
        last = state.last_success_at if state else None
        return {
            "ready": last is not None,
            "stale": last is None or (datetime.now(UTC).replace(tzinfo=None) - last).total_seconds() > 86400,
            "last_success_at": last.isoformat(timespec="seconds") + "Z" if last else None,
            "row_count": state.row_count if state else 0,
            "last_error": state.last_error if state else "",
        }


async def sync(redis, force=False):
    from .service import remote_rows

    current = await status()
    if not force and not current["stale"]:
        return current
    try:
        async with write_lock(redis):
            current = await status()
            if not force and not current["stale"]:
                return current
            async with asyncio.timeout(180):
                rows = await remote_rows()
                entries = {str(row["id"]): model(row) for row in rows}
                async with async_db_session() as db, db.begin():
                    await db.execute(delete(MirrorModel))
                    db.add_all(list(entries.values()))
                    state = await db.get(MirrorStateModel, 1)
                    if state is None:
                        state = MirrorStateModel(id=1)
                        db.add(state)
                    state.last_success_at = datetime.now(UTC).replace(tzinfo=None)
                    state.row_count, state.last_error = len(entries), ""
        return await status()
    except Exception as exc:
        async with async_db_session() as db, db.begin():
            state = await db.get(MirrorStateModel, 1)
            if state is None:
                state = MirrorStateModel(id=1, last_success_at=None)
                db.add(state)
            state.last_error = "映射同步未完成，保留上次完整数据，请手动同步重试"
        if isinstance(exc, CustomException):
            raise
        raise CustomException(msg="映射同步超时或失败，保留上次完整数据，请稍后重试") from exc


async def ensure_ready(redis):
    if not (await status())["ready"]:
        raise CustomException(msg="本地映射副本尚未初始化，请先在 1688 映射管理中手动同步；采集不会等待全量同步")


async def rows(product_id=None):
    async with async_db_session() as db:
        query = select(MirrorModel).order_by(MirrorModel.product_id, MirrorModel.id)
        if product_id is not None:
            query = query.where(MirrorModel.product_id == str(product_id))
        return [dict(row.payload) for row in (await db.scalars(query)).all()]


async def refresh(product_id):
    """写后回读：仅替换一个来源，调用者持有写锁。"""
    from .service import remote_rows

    values = await remote_rows(platformQueryType="productId", platformQueryText=str(product_id))
    entries = {str(row["id"]): model(row) for row in values}
    async with async_db_session() as db, db.begin():
        await db.execute(delete(MirrorModel).where(MirrorModel.product_id == str(product_id)))
        db.add_all(list(entries.values()))
        await db.flush()
        state = await db.get(MirrorStateModel, 1)
        if state:
            state.row_count = await db.scalar(select(func.count()).select_from(MirrorModel))
    return [dict(row.payload) for row in entries.values()]


async def release_deleted_item_links(redis, db, client, item_ids, *, confirmed=False):
    """Only release mappings to a specifically confirmed deleted ERP item."""
    targets = {str(item_id) for item_id in item_ids}
    if not targets:
        return True
    entries = {(product, target) for product, target in (await db.execute(
        select(MirrorModel.product_id, MirrorModel.sys_item_id).where(
        MirrorModel.sys_item_id.in_(targets)
    ).distinct())).all()}
    entries.update((product, str(target)) for product, target in (await db.execute(
        select(SourceModel.product_id, SourceModel.sys_item_id).where(
            SourceModel.sys_item_id.in_([int(target) for target in targets])
        ).distinct()
    )).all())
    if not entries:
        return True
    try:
        if not confirmed:
            targets = await confirmed_deleted_items(client, {target for _, target in entries})
        if not targets:
            return True
        sources = {product for product, target in entries if target in targets}
        for product in sorted(sources):
            await refresh_and_release_deleted(redis, product, targets)
        return True
    except Exception as exc:
        logger.warning("快麦已删商品的 1688 映射清理待确认：{}", type(exc).__name__)
        return False


async def confirmed_deleted_items(client, targets):
    deleted = set()
    for target in sorted(targets):
        try:
            item = await client.get_item(sys_item_id=int(target))
        except CustomException as exc:
            if not is_item_not_found(exc):
                raise
            deleted.add(target)
        else:
            if not item:
                raise CustomException(msg="快麦未明确确认原映射目标已删除，请同步映射后核对")
    return deleted


async def refresh_and_release_deleted(redis, product_id, deleted_targets):
    async with write_lock(redis):
        current = await refresh(product_id)
        release_ids = [row["id"] for row in current if row.get("sysItemId") in deleted_targets]
        if not release_ids:
            return current
        error = None
        try:
            for record_id in release_ids:
                await mark_pending(record_id)
                await cli.call(cli.RELEASE, {"ids": record_id})
        except CustomException as exc:
            error = exc
        finally:
            current = await refresh(product_id)
        if any(row.get("sysItemId") in deleted_targets for row in current):
            raise CustomException(msg="旧映射解绑未确认，请到 1688 映射核对后重试") from error
        return current


def image_url(value):
    value = (value or "").split(";")[0].strip()
    if value.startswith("//"):
        return "https:" + value
    if value.startswith(("img/ibank/", "/img/ibank/")):
        return "https://cbu01.alicdn.com/" + value.lstrip("/")
    return value if value.startswith(("https://", "http://")) else ""


def public(row, count):
    pid = str(row["productId"])
    return {
        "id": str(row["id"]),
        "product_id": pid,
        "source_url": f"https://detail.1688.com/offer/{pid}.html",
        "main_image": image_url(row.get("images")),
        "spec_image": image_url(row.get("skuImage")),
        "spec_name": row.get("specName") or "默认",
        "unit_price": row.get("platformPrice"),
        "merchant_code": row.get("skuOuterId") or row.get("outerId") or "",
        "title": row.get("title") or "",
        "properties_name": row.get("propertiesName") or "",
        "agreement_price": row.get("priceImport"),
        "mapped": bool(row.get("sysItemId")),
        "target_count": count,
        "pending": bool(row.get("_pending")),
    }


async def page(product_id="", keyword="", mapped="", page_no=1, page_size=20):
    values = await rows()
    counts = {}
    for row in values:
        if row.get("sysItemId"):
            counts.setdefault(str(row["productId"]), set()).add(str(row["sysItemId"]))
    found = []
    for row in values:
        pid = str(row["productId"])
        if product_id and product_id not in pid:
            continue
        if mapped and bool(row.get("sysItemId")) != (mapped == "mapped"):
            continue
        if keyword and keyword.lower() not in " ".join(str(row.get(k) or "") for k in ("skuOuterId", "outerId", "title", "specName", "propertiesName")).lower():
            continue
        found.append(public(row, len(counts.get(pid, set()))))
    return {"items": found[(page_no - 1) * page_size : page_no * page_size], "total": len(found)}


async def mark_pending(record_id):
    async with async_db_session() as db, db.begin():
        row = await db.get(MirrorModel, str(record_id))
        if row:
            row.payload = {**row.payload, "_pending": True}


async def update_sources(product_id, verified):
    """确认后的映射结果更新来源关系；解绑不删除采集来源事实。"""
    async with async_db_session() as db, db.begin():
        sources = list((await db.scalars(select(SourceModel).where(SourceModel.product_id == product_id))).all())
        targets = {str(r["sysItemId"]) for r in verified if r.get("sysItemId")}
        for target in targets:
            if not any(str(s.sys_item_id) == target for s in sources):
                first = next(r for r in verified if str(r.get("sysItemId")) == target)
                source = SourceModel(product_id=product_id, source_url=f"https://detail.1688.com/offer/{product_id}.html", sys_item_id=int(target), outer_id=first.get("outerId") or "", sku_links=[])
                db.add(source)
                sources.append(source)
        for source in sources:
            target_rows = [r for r in verified if str(r.get("sysItemId")) == str(source.sys_item_id)]
            old = {r["sku_outer_id"]: dict(r) for r in source.sku_links}
            for link in old.values():
                link.pop("mapping_id", None)
            for row in target_rows:
                code = row.get("skuOuterId") or row.get("outerId") or ""
                old[code] = {
                    **old.get(code, {}),
                    "sku_outer_id": code,
                    "source_sku_id": str(row.get("skuId") or ""),
                    "source_spec_name": row.get("specName") or "默认",
                    "spec_id": str(row.get("specId") or ""),
                    "mapping_id": str(row["id"]),
                    "sys_sku_id": str(row.get("sysSkuId") or ""),
                }
            source.sku_links = list(old.values())
            source.mapping_state = "success" if target_rows else "unmapped"
            source.mapping_message = "已回读确认映射关系" if target_rows else "已解绑，来源信息保留"


def target_query():
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    # 无规格商品可按主编码映射；有 SKU 但全停用的商品不能退化为主编码。
    return select(ItemModel, ItemSkuModel).outerjoin(ItemSkuModel, ItemSkuModel.item_id == ItemModel.id).where(
        ItemModel.is_deleted.is_(False), ItemModel.status == 0, ItemModel.active_status == 1,
        or_(ItemSkuModel.active_status == 1, ItemSkuModel.id.is_(None)))


async def occupied_codes(db, exclude_record_id=None):
    query = select(MirrorModel.payload)
    if exclude_record_id is not None:
        query = query.where(MirrorModel.id != exclude_record_id)
    return {str(code) for payload in await db.scalars(query)
            if payload.get("sysItemId") or payload.get("_pending")
            if (code := payload.get("skuOuterId") or payload.get("outerId"))}


async def target_skus(db, keyword=""):
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    query = target_query()
    occupied = await occupied_codes(db)
    if occupied:
        query = query.where(func.coalesce(ItemSkuModel.sku_outer_id, ItemModel.outer_id).not_in(occupied))
    if keyword:
        query = query.where(or_(ItemSkuModel.sku_outer_id.contains(keyword, autoescape=True),
                                ItemModel.outer_id.contains(keyword, autoescape=True),
                                ItemModel.title.contains(keyword, autoescape=True)))
    records = (await db.execute(query.order_by(ItemModel.outer_id, ItemSkuModel.sku_outer_id).limit(100))).all()
    return [{"code": sku.sku_outer_id if sku else item.outer_id,
             "label": f"{sku.sku_outer_id if sku else item.outer_id} · {item.title} · {sku.properties_name if sku else '无规格'}"}
            for item, sku in records]


async def act(redis, record_id, sku_code=None, unbind=False, *, replace_confirmed=False, expected_code=""):
    await ensure_ready(redis)
    async with write_lock(redis):
        async with async_db_session() as db:
            entry = await db.get(MirrorModel, record_id)
            if entry is None:
                raise CustomException(msg="记录不存在，请同步后重试")
            original = dict(entry.payload)
            pid = entry.product_id
            if original.get("_pending"):
                raise CustomException(msg="上次写入结果待确认，请先同步映射")
            if unbind and not original.get("sysItemId"):
                raise CustomException(msg="该规格未映射，无需解绑")
            if not unbind:
                from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel

                matches = (await db.execute(target_query().where(or_(ItemSkuModel.sku_outer_id == sku_code,
                    and_(ItemSkuModel.id.is_(None), ItemModel.outer_id == sku_code))))).all()
                if len(matches) != 1:
                    raise CustomException(msg="请选择本地商品档案中唯一有效的规格")
                target_id = str(matches[0][0].sys_item_id)
                if (original.get("skuOuterId") or original.get("outerId")) == sku_code and str(original.get("sysItemId")) == target_id:
                    return {"message": "该关系已存在，无需重复添加"}
                if original.get("sysItemId"):
                    if not replace_confirmed:
                        raise CustomException(msg="该规格已有映射，请确认更换目标后再提交")
                if replace_confirmed and expected_code != (original.get("skuOuterId") or original.get("outerId") or ""):
                    raise CustomException(msg="原映射已变化，请刷新后重新确认")
                if sku_code in await occupied_codes(db, exclude_record_id=record_id):
                    raise CustomException(msg="所选目标已被映射，请刷新后选择未映射的规格或无规格商品")
        await mark_pending(record_id)
        error = None
        try:
            if unbind:
                await cli.call(cli.RELEASE, {"ids": record_id})
            else:
                await cli.call(cli.BIND, [{"id": int(record_id), "outerIds": [sku_code], "action": 2 if original.get("sysItemId") else 0}])
        except CustomException as exc:
            error = exc
        try:
            verified = await refresh(pid)
        except Exception as exc:
            raise CustomException(msg="快麦操作结果待确认，请先同步映射，勿直接重复提交") from exc
        if unbind:
            success = not any(str(r.get("id")) == record_id and r.get("sysItemId") for r in verified)
        else:
            success = any(str(r.get("specId") or "") == str(original.get("specId") or "")
                          and (r.get("skuOuterId") or r.get("outerId")) == sku_code
                          and str(r.get("sysItemId")) == target_id for r in verified)
            if original.get("sysItemId"):
                bound = [r for r in verified if str(r.get("specId") or "") == str(original.get("specId") or "") and r.get("sysItemId")]
                success = success and len(bound) == 1
        if not success:
            raise error or CustomException(msg="快麦回读未确认本次操作，请同步后核对")
        await update_sources(pid, verified)
        return {"message": "已解绑并回读确认" if unbind else "已更换映射并回读确认" if original.get("sysItemId") else "已添加映射并回读确认"}
