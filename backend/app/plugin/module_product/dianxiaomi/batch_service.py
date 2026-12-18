import asyncio
import logging
import hashlib
import json
from contextlib import AsyncExitStack
from collections import Counter

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.archive.crud import ItemCRUD
from app.plugin.module_product.capture.config import capture_settings
from app.plugin.module_product.capture.pool_model import CapturedProduct
from app.plugin.module_product.capture.pool_service import capture_image, formal_product, product_data
from app.plugin.module_product.capture.schema import SessionScopeSchema
from app.plugin.module_product.capture.service import CaptureServiceUnavailable, _run, access, canonical_offer_url, entry, operation, status
from app.plugin.module_product.dianxiaomi_workflow import LISTING_BATCH_BYTES
from app.plugin.module_product.mapping.mirror import image_url as mirror_image_url
from app.plugin.module_product.mapping.model import MirrorModel, SourceModel
from . import listing

# 已接通待发布保存与回查的平台才开放新批次。
PLATFORMS = {"速卖通全托管": "aliexpress_full", "coupang": "coupang"}
PENDING_PLATFORMS = {"aliexpress_full"}
LOGIN_SCOPE = SessionScopeSchema(platform="dianxiaomi", session_name="default-dianxiaomi")


async def _collector_call(action, call):
    try:
        return await _run(action, call, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"{action}失败，暂时无法连接 Collector，请稍后重试") from exc


async def source_media(db, product_ids):
    if not product_ids:
        return {}
    media = {}
    mirrors = await db.execute(select(
        MirrorModel.product_id, MirrorModel.payload["images"].as_string(),
    ).where(MirrorModel.product_id.in_(product_ids)).order_by(MirrorModel.id))
    for product_id, images in mirrors:
        value = media.setdefault(product_id, {})
        if not value.get("image") and isinstance(images, str):
            value["image"] = mirror_image_url(images)
    snapshots = await db.execute(select(
        CapturedProduct.source_id, CapturedProduct.snapshot["title"].as_string(),
        CapturedProduct.snapshot["images"][0].as_string(),
    ).where(CapturedProduct.source_id.in_(product_ids)))
    for product_id, title, image in snapshots:
        value = media.setdefault(product_id, {})
        if title:
            value["title"] = title
        if image := capture_image(image):
            value["image"] = image
    return media


def source_option(row, media, *, source_title=None):
    return {**row, "title": source_title or media.get("title") or "", "image": media.get("image") or None}


async def source_options(auth, db, keyword=""):
    search = {"active_status": 1}
    stmt = select(SourceModel)
    if keyword.isdigit():
        stmt = stmt.where(SourceModel.product_id == keyword)
    source_rows = (await db.scalars(stmt.order_by(SourceModel.id.desc()).limit(500))).all()
    item_ids = {row.sys_item_id for row in source_rows}
    items = await ItemCRUD(auth, db).get_list(search={**search, "sys_item_id": ("in", list(item_ids))}) if item_ids else []
    by_id = {item.sys_item_id: item for item in items}
    statement = select(CapturedProduct).where(CapturedProduct.is_deleted.is_(False))
    if keyword.isdigit():
        statement = statement.where(CapturedProduct.source_id == keyword)
    elif keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(
            CapturedProduct.title.contains(keyword) | CapturedProduct.code.ilike(pattern)
            | CapturedProduct.snapshot["title"].as_string().ilike(pattern)
        )
    rows = (await db.scalars(statement.order_by(CapturedProduct.id.desc()).limit(100))).all()
    visible_sources = {row.product_id for row in source_rows if row.sys_item_id in by_id}
    product_ids = visible_sources | {row.source_id for row in rows}
    media = await source_media(db, product_ids)
    options = []
    for row in source_rows:
        item = by_id.get(row.sys_item_id)
        if not item:
            continue
        value = media.get(row.product_id, {})
        if keyword and not keyword.isdigit() and not any(
            keyword.casefold() in text.casefold() for text in (item.title or "", row.title or value.get("title") or "")
        ):
            continue
        options.append(source_option(
            {"id": row.id, "code": item.outer_id, "source_url": row.source_url}, value, source_title=row.title,
        ))
    formal_urls = {row["source_url"] for row in options}
    extra_rows = [row for row in rows if row.source_url not in formal_urls]
    product_ids = [row.source_id for row in extra_rows]
    linked_ids = set(await db.scalars(select(SourceModel.product_id).where(
        SourceModel.product_id.in_(product_ids)
    ))) if product_ids else set()
    pool_options = []
    for row in extra_rows:
        if row.source_id not in linked_ids:
            pool_options.append(source_option(product_data(row), media.get(row.source_id, {})))
            continue
        try:
            formal = await formal_product(auth, db, row.source_id)
        except CustomException:
            continue
        if formal:
            source, item = formal
            pool_options.append(source_option(
                {"id": source.id, "code": item.outer_id, "source_url": row.source_url},
                media.get(row.source_id, {}),
                source_title=source.title,
            ))
    return options[:100] + pool_options


async def shop_options(auth, db):
    # 采集权限由入口校验；打标店铺是共享目标，只读取选择器需要的字段。
    stores = await db.execute(
        select(StoreModel.id, StoreModel.store_name, StoreModel.platform)
        .where(StoreModel.is_deleted.is_(False), StoreModel.status == 0, StoreModel.dianxiaomi_enabled.is_(True))
        .order_by(StoreModel.id)
    )
    return [
        {"id": store.id, "name": store.store_name.strip(), "platform": platform,
         "disabled": platform not in PENDING_PLATFORMS}
        for store in stores
        if (platform := PLATFORMS.get(store.platform.strip().casefold())) and store.store_name.strip()
    ]


async def eligible_shops(auth, db):
    return [shop for shop in await shop_options(auth, db) if not shop["disabled"]]


async def submit_batch(auth, db, source_ids, store_ids, request_key, pool_ids=(), *, sku_selections=None, redis=None, regenerate=False, background=False):
    source_ids = list(dict.fromkeys(source_ids))
    pool_ids = list(dict.fromkeys(pool_ids))
    if not 1 <= len(source_ids) + len(pool_ids) <= 30:
        raise CustomException(msg="请选择 1 至 30 件商品")
    rows = (await db.scalars(select(SourceModel).where(SourceModel.id.in_(source_ids)))).all() if source_ids else []
    ids = {row.sys_item_id for row in rows}
    items = await ItemCRUD(auth, db).get_list(search={"sys_item_id": ("in", list(ids)), "active_status": 1}) if ids else []
    allowed = {item.sys_item_id for item in items}
    if len(rows) != len(source_ids) or any(row.sys_item_id not in allowed for row in rows):
        raise CustomException(msg="有商品不存在、已停用或不可访问，请刷新采集池")
    pool_rows = (await db.scalars(select(CapturedProduct).where(
        CapturedProduct.id.in_(pool_ids), CapturedProduct.is_deleted.is_(False),
    ))).all() if pool_ids else []
    if len(pool_rows) != len(pool_ids):
        raise CustomException(msg="有采集产品不存在，请刷新采集池")
    for product in pool_rows:
        await formal_product(auth, db, product.source_id)

    local_shops = await eligible_shops(auth, db)
    by_store = {row["id"]: row for row in local_shops}
    if not store_ids or any(store_id not in by_store for store_id in store_ids):
        raise CustomException(msg="请选择已启用店小秘采集的可用速卖通全托管店铺。Coupang 暂停新任务入队")
    shops = [by_store[store_id] for store_id in dict.fromkeys(store_ids)]
    local_counts = Counter((shop["platform"], shop["name"].casefold()) for shop in local_shops)
    if any(local_counts[shop["platform"], shop["name"].casefold()] > 1 for shop in shops):
        raise CustomException(msg="所选店铺在同一平台下重名，请在店铺管理核对店小秘采集标记")
    targets = [
        {"platform": shop["platform"], "name": shop["name"], "draft_name": shop["name"]}
        for shop in shops
    ]
    by_source = {row.id: canonical_offer_url(row.source_url) for row in rows}
    by_pool = {row.id: canonical_offer_url(row.source_url) for row in pool_rows}
    payload = {
        "source_urls": list(dict.fromkeys([by_source[id_] for id_ in source_ids] + [by_pool[id_] for id_ in pool_ids])),
        "shops": targets,
    }
    source_refs = {by_pool[id_]: (id_, True) for id_ in pool_ids}
    source_refs.update({by_source[id_]: (id_, False) for id_ in source_ids})
    if len(source_refs) != len(source_ids) + len(pool_ids):
        raise CustomException(msg="同一来源链接请只选择一次")
    if regenerate and (len(source_refs) != 1 or len(targets) != 1):
        raise CustomException(msg="重新生成并更新时请选择一件商品和一家店铺")
    async with AsyncExitStack() as stack:
        locks = []
        if redis is not None:
            for url in sorted(source_refs):
                for shop in sorted(targets, key=lambda t: t["name"]):
                    lock = redis.lock(f"dx:prepare:{url}:{shop['platform']}:{shop['name']}", timeout=900)
                    if not await lock.acquire(blocking=False):
                        raise CustomException(msg="所选商品正在为该店铺生成资料，请勿重复提交")
                    locks.append(lock)
                    stack.push_async_callback(_release_owned, lock)
        check = await _collector_call("核对待发布记录", lambda client: client.request(
            "POST", "dianxiaomi/preflight", json=payload
        ))
        groups, record, skipped = _plan(payload, check["matches"], regenerate)
        if not groups:
            return {"skipped": skipped, "submitted": 0}
        all_refs = source_refs
        source_refs = {url: all_refs[url] for urls in groups.values() for url in urls}
        selected = None
        if sku_selections is not None:
            selections = {(row.id, row.from_pool): row.sku_codes for row in sku_selections}
            if len(selections) != len(sku_selections) or set(selections) != set(all_refs.values()):
                raise CustomException(msg="请为每件商品确认刊登 SKU，同一来源链接请只选择一次")
            selected = {ref: selections[ref] for ref in source_refs.values()}
        if background:
            snapshot = await listing.snapshot_batch(auth, db, source_refs, selected)
            reserved = []
            results = []
            try:
                for indices, urls in groups.items():
                    part = {"source_urls": urls, "shops": [targets[i] for i in indices]}
                    key = f"dx:{auth.user.id}:{request_key}"
                    if skipped:
                        identity = json.dumps([urls, part["shops"]]).encode()
                        key += ":" + hashlib.sha256(identity).hexdigest()[:16]
                    job = await _stage(part, key, "reserve", record=record)
                    results.append(job)
                    if not job.get("replayed"):
                        reserved.append((part, key, job["job_id"]))
            except BaseException:
                await _abandon(reserved)
                raise
            if reserved:
                task = asyncio.create_task(_generate(reserved, source_refs, snapshot, sku_selections, record, redis))
                _tasks.add(task)
                task.add_done_callback(_tasks.discard)
            return {**results[0], "submitted": len(results), "skipped": skipped}
        args = () if selected is None else (selected,)
        prepared = await listing.prepare_batch(auth, db, source_refs, *args, redis=redis)
        _apply_choices(prepared, source_refs, sku_selections, record)
        jobs = []
        for indices, urls in groups.items():
            part = {"source_urls": urls, "shops": [targets[i] for i in indices],
                    "listings": {url: prepared[url] for url in urls}}
            if record:
                part["refresh_record_id"] = record
            if len(json.dumps(part, ensure_ascii=False).encode()) > LISTING_BATCH_BYTES:
                raise CustomException(msg="本批数据超过 Collector 限额，请分批加入")
            jobs.append(part)
        for lock in locks:
            if not await lock.owned():
                raise CustomException(msg="生成资料超时，请重新提交")
        results = []
        for part in jobs:
            key = f"dx:{auth.user.id}:{request_key}"
            if skipped:
                identity = json.dumps([part["source_urls"], part["shops"]]).encode()
                key += ":" + hashlib.sha256(identity).hexdigest()[:16]
            results.append(await _collector_call("加入店小秘工作流", lambda client: client.request(
                "POST", "dianxiaomi/jobs", json=part, headers={"Idempotency-Key": key}
            )))
        return {**results[0], "submitted": len(results), "skipped": skipped}


async def _release_owned(lock):
    if await lock.owned():
        await lock.release()


def _plan(payload, matches, regenerate):
    known = {(row["url"], row["platform"], row["name"]): row for row in matches}
    groups, record, skipped = {}, None, []
    for url in payload["source_urls"]:
        indices = []
        for i, shop in enumerate(payload["shops"]):
            match = known.get((url, shop["platform"], shop["name"]))
            if match and match["busy"]:
                reason = "排队或执行中"
            elif regenerate:
                if not match or not match["record"]:
                    raise CustomException(msg="未找到已确认的待发布记录，请先加入工作流")
                record = match["record"]
                indices.append(i)
                continue
            elif match:
                identifier = match.get("batch_id")
                reason = f"本机已有批次 {identifier[:8]}" if identifier else "本机已有待发布关联记录"
            else:
                indices.append(i)
                continue
            skipped.append(f"{url.split('/')[-1].split('.')[0]} · {shop['name']} · {reason}")
        if indices:
            groups.setdefault(tuple(indices), []).append(url)
    return groups, record, skipped


async def delete_job(job_id, selection):
    result = await _collector_call("核实并删除", lambda client: client.request(
        "POST", f"dianxiaomi/jobs/{job_id}/delete", json=selection, timeout=60,
    ))
    if "blocked" in result:
        raise CustomException(msg="未删除。" + result["blocked"])
    return result


async def queue_overview():
    return await _collector_call("读取店小秘队列", lambda client: client.request("GET", "dianxiaomi/queue"))


async def set_switch(enabled):
    return await _collector_call("修改店小秘开关", lambda client: client.request(
        "POST", "dianxiaomi/switch", json={"enabled": enabled}
    ))


async def batch_result(db, job_id):
    result = await _collector_call("读取店小秘结果", lambda client: client.request("GET", f"dianxiaomi/jobs/{job_id}/result"))
    items = result.get("items") or []
    ids = {row["source_url"]: canonical_offer_url(row["source_url"]).rsplit("/", 1)[1].removesuffix(".html")
           for row in items}
    media = await source_media(db, set(ids.values()))
    return {**result, "items": [
        {**row, "image": media.get(ids[row["source_url"]], {}).get("image") or None}
        for row in items
    ]}


async def login_status():
    return await status(LOGIN_SCOPE, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_access():
    return await access(LOGIN_SCOPE, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_progress(operation_id):
    return await operation(operation_id, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_entry(operation_id):
    return await entry(operation_id, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


_tasks = set()


def _apply_choices(prepared, source_refs, sku_selections, record):
    # The operator's choice belongs to this submission, never to cached AI output.
    power_by_ref = {(row.id, row.from_pool): (row.power_supply or "").strip() for row in sku_selections or ()}
    for url, ref in source_refs.items():
        data = prepared[url].get("listing")
        if data is not None:
            supply = power_by_ref.get(ref)
            data.pop("power_supply", None)
            if supply and supply != "无电源":
                data["power_supply"] = supply
            for variant in data.get("variants", []):
                variant.setdefault("supply_price_cny", None)
        if record and (not data or not data.get("title")):
            raise CustomException(msg="未生成有效刊登资料，已保留原待发布记录")


async def _stage(part, key, action, identifier="", record=None):
    headers = {"Idempotency-Key": key}
    part = {"preparation": action, "batch": part, "job_id": identifier, "refresh": record}
    return await _collector_call("登记店小秘任务", lambda client: client.request(
        "POST", "dianxiaomi/jobs", json=part, headers=headers
    ))


async def _abandon(jobs):
    await asyncio.gather(*(_stage(part, key, "fail", identifier) for part, key, identifier in jobs),
                         return_exceptions=True)


async def _generate(jobs, sources, snapshot, selections, record, redis):
    async def heartbeat():
        while True:
            await asyncio.sleep(30)
            await asyncio.gather(*(_stage(part, key, "heartbeat", identifier)
                                   for part, key, identifier in jobs), return_exceptions=True)

    pulse = asyncio.create_task(heartbeat())
    try:
        batch_ids = {url: identifier for part, _, identifier in jobs for url in part["source_urls"]}
        prepared = await listing.render_batch(sources, snapshot, redis=redis, batch_ids=batch_ids)
        _apply_choices(prepared, sources, selections, record)
        for job in list(jobs):
            part, key, identifier = job
            body = {**part, "listings": {url: prepared[url] for url in part["source_urls"]}}
            if record:
                body["refresh_record_id"] = record
            try:
                if len(json.dumps(body, ensure_ascii=False).encode()) > LISTING_BATCH_BYTES:
                    raise ValueError("listing_batch_too_large")
                await _stage(body, key, "ready", identifier)
                jobs.remove(job)
            except Exception as exc:
                logging.warning("dx ready %s %s", identifier, type(exc).__name__)
    except Exception as exc:
        logging.warning("dx prepare %s %s", [job[2] for job in jobs], type(exc).__name__)
    finally:
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        await _abandon(jobs)
