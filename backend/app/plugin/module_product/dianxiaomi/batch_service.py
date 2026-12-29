import asyncio
import logging
import hashlib
import json
from contextlib import AsyncExitStack
from collections import Counter

from sqlalchemy import exists, literal, select, union_all

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_product.archive.crud import ItemCRUD
from app.plugin.module_product.archive.model import ItemModel
from app.plugin.module_product.capture.config import capture_settings
from app.plugin.module_product.capture.pool_model import CapturedProduct, ProductCategoryReview
from app.plugin.module_product.capture.pool_service import capture_image, formal_product
from app.plugin.module_product.capture.schema import SessionScopeSchema
from app.plugin.module_product.capture.service import CaptureServiceUnavailable, _run, access, canonical_offer_url, entry, operation, status
from app.plugin.module_product.dianxiaomi_workflow import LISTING_BATCH_BYTES
from app.plugin.module_product.library.category_review import mark_platform_mismatch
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


async def source_options(auth, db, keyword="", *, times=None, excluded=(), page=1, page_size=20):
    # 先查轻量索引，只为当前页加载图片。已转快麦的来源沿用档案权限和编码。
    source, pool, item = SourceModel, CapturedProduct, ItemModel
    conditions = await ItemCRUD(auth, db)._build_conditions(active_status=1)
    stamp = pool.snapshot["collected_at"].as_float()
    formal = select(
        source.id, source.product_id, source.source_url, source.title, item.outer_id,
        literal(False), stamp,
    ).select_from(source).join(item, item.sys_item_id == source.sys_item_id).outerjoin(
        pool, pool.source_id == source.product_id
    ).where(*conditions)
    library = select(
        pool.id, pool.source_id, pool.source_url, pool.title, pool.code, literal(True), stamp,
    ).where(pool.is_deleted.is_(False), ~exists().where(source.product_id == pool.source_id))
    if keyword.isdigit():
        formal = formal.where(source.product_id == keyword)
        library = library.where(pool.source_id == keyword)
    elif keyword:
        def contains(column):
            return column.icontains(keyword, autoescape=True)

        pool_match = contains(pool.title) | contains(pool.code) | contains(pool.snapshot["title"].as_string())
        formal = formal.where(contains(source.title) | contains(item.title) | contains(item.outer_id)
                              | (pool.is_deleted.is_(False) & pool_match))
        library = library.where(pool_match)
    times = times or {}
    blocked = set(excluded)
    candidates = []
    for row in await db.execute(union_all(formal, library)):
        identifier, offer, _, _, _, from_pool, captured = row
        url = f"https://detail.1688.com/offer/{offer}.html"
        if url in blocked:
            continue
        saved = captured if isinstance(captured, (int, float)) else 0
        candidates.append((max(times.get(url, 0), saved), identifier, from_pool, row))
    candidates.sort(key=lambda entry: entry[:3], reverse=True)
    total = len(candidates)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    current = candidates[(page - 1) * page_size:page * page_size]
    media = await source_media(db, [row[1] for _, _, _, row in current])
    sources = []
    for _, _, _, (identifier, offer, url, title, code, from_pool, _) in current:
        option = {"id": identifier, "code": code, "source_url": url}
        if from_pool:
            option["from_pool"] = True
        sources.append(source_option(option, media.get(offer, {}), source_title=title))
    return {"sources": sources, "total": total, "page": page, "page_size": page_size}


async def pool_options(auth, db, keyword, store_ids, page, page_size):
    shops = await shop_options(auth, db)
    excluded = []
    if store_ids:
        targets = selected_targets([shop for shop in shops if not shop["disabled"]], store_ids)
        if len({target["platform"] for target in targets}) != len(targets):
            raise CustomException(msg="采集池每个平台只能选择一家店铺")
        excluded = await _collector_call("读取店铺采集记录", lambda client: client.request(
            "POST", "dianxiaomi/coverage", json={"shops": targets}
        ))
    try:
        times = await _run("读取 1688 采集时间", lambda client: client.request("GET", "products/collection-times"))
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg="无法读取 1688 采集时间，请稍后重试") from exc
    result = await source_options(auth, db, keyword, times=times, excluded=excluded, page=page, page_size=page_size)
    return {**result, "shops": shops}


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


def selected_targets(local_shops, store_ids):
    by_store = {row["id"]: row for row in local_shops}
    if not store_ids or any(store_id not in by_store for store_id in store_ids):
        raise CustomException(msg="请选择已启用店小秘采集的可用速卖通全托管店铺。Coupang 暂停新任务入队")
    shops = [by_store[store_id] for store_id in dict.fromkeys(store_ids)]
    local_counts = Counter((shop["platform"], shop["name"].casefold()) for shop in local_shops)
    if any(local_counts[shop["platform"], shop["name"].casefold()] > 1 for shop in shops):
        raise CustomException(msg="所选店铺在同一平台下重名，请在店铺管理核对店小秘采集标记")
    return [
        {"platform": shop["platform"], "name": shop["name"], "draft_name": shop["name"]}
        for shop in shops
    ]


async def submit_batch(auth, db, source_ids, store_ids, request_key, pool_ids=(), *, sku_selections=None, redis=None, background=False):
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
    targets = selected_targets(local_shops, store_ids)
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
    blocked = await db.execute(select(CapturedProduct.source_url, CapturedProduct.code).join(
        ProductCategoryReview, ProductCategoryReview.product_id == CapturedProduct.id,
    ).where(
        CapturedProduct.is_deleted.is_(False),
        CapturedProduct.source_id.in_([row.product_id for row in rows] + [row.source_id for row in pool_rows]),
        ProductCategoryReview.state == "abnormal",
    ))
    abnormal = {canonical_offer_url(url): code for url, code in blocked}
    blocked_messages = [f"{code} · 产品库类目待核对，请先处理「异常信息」" for code in abnormal.values()]
    payload["source_urls"] = [url for url in payload["source_urls"] if url not in abnormal]
    if not payload["source_urls"]:
        return {"skipped": blocked_messages, "submitted": 0}
    async with AsyncExitStack() as stack:
        locks = []
        if redis is not None:
            for url in sorted(payload["source_urls"]):
                for shop in sorted(targets, key=lambda t: t["name"]):
                    lock = redis.lock(f"dx:prepare:{url}:{shop['platform']}:{shop['name']}", timeout=900)
                    if not await lock.acquire(blocking=False):
                        raise CustomException(msg="所选商品正在为该店铺生成资料，请勿重复提交")
                    locks.append(lock)
                    stack.push_async_callback(_release_owned, lock)
        check = await _collector_call("核对待发布记录", lambda client: client.request(
            "POST", "dianxiaomi/preflight", json=payload
        ))
        groups, skipped = _plan(payload, check["matches"])
        skipped = blocked_messages + skipped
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
                    job = await _stage(part, key, "reserve")
                    results.append(job)
                    if not job.get("replayed"):
                        reserved.append((part, key, job["job_id"]))
            except BaseException:
                await _abandon(reserved)
                raise
            if reserved:
                task = asyncio.create_task(_generate(reserved, source_refs, snapshot, sku_selections, redis))
                _tasks.add(task)
                task.add_done_callback(_tasks.discard)
            return {**results[0], "submitted": len(results), "skipped": skipped}
        args = () if selected is None else (selected,)
        prepared = await listing.prepare_batch(auth, db, source_refs, *args, redis=redis)
        await _record_category_mismatches(db, prepared)
        _apply_choices(prepared, source_refs, sku_selections)
        jobs = []
        for indices, urls in groups.items():
            part = {"source_urls": urls, "shops": [targets[i] for i in indices],
                    "listings": {url: prepared[url] for url in urls}}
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


def _plan(payload, matches):
    known = {(row["url"], row["platform"], row["name"]): row for row in matches}
    groups, skipped = {}, []
    for url in payload["source_urls"]:
        indices = []
        for i, shop in enumerate(payload["shops"]):
            match = known.get((url, shop["platform"], shop["name"]))
            if match and match["busy"]:
                reason = "排队或执行中"
            elif match:
                identifier = match.get("batch_id")
                reason = f"本机已有批次 {identifier[:8]}" if identifier else "本机已有待发布关联记录"
            else:
                indices.append(i)
                continue
            skipped.append(f"{url.split('/')[-1].split('.')[0]} · {shop['name']} · {reason}")
        if indices:
            groups.setdefault(tuple(indices), []).append(url)
    return groups, skipped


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


async def _record_category_mismatches(db, prepared):
    matches = [item["category_mismatch"] for item in prepared.values() if item.get("category_mismatch")]
    for item in sorted(matches, key=lambda item: item["product_id"]):
        await mark_platform_mismatch(db, item["product_id"], item["revision"])


def _apply_choices(prepared, source_refs, sku_selections):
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


async def _stage(part, key, action, identifier=""):
    headers = {"Idempotency-Key": key}
    part = {"preparation": action, "batch": part, "job_id": identifier}
    return await _collector_call("登记店小秘任务", lambda client: client.request(
        "POST", "dianxiaomi/jobs", json=part, headers=headers
    ))


async def _abandon(jobs):
    await asyncio.gather(*(_stage(part, key, "fail", identifier) for part, key, identifier in jobs),
                         return_exceptions=True)


async def _generate(jobs, sources, snapshot, selections, redis):
    async def heartbeat():
        while True:
            await asyncio.sleep(30)
            await asyncio.gather(*(_stage(part, key, "heartbeat", identifier)
                                   for part, key, identifier in jobs), return_exceptions=True)

    pulse = asyncio.create_task(heartbeat())
    try:
        batch_ids = {url: identifier for part, _, identifier in jobs for url in part["source_urls"]}
        prepared = await listing.render_batch(sources, snapshot, redis=redis, batch_ids=batch_ids)
        if any(item.get("category_mismatch") for item in prepared.values()):
            from app.core.database import async_db_session

            async with async_db_session() as db, db.begin():
                await _record_category_mismatches(db, prepared)
        _apply_choices(prepared, sources, selections)
        for job in list(jobs):
            part, key, identifier = job
            body = {**part, "listings": {url: prepared[url] for url in part["source_urls"]}}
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
