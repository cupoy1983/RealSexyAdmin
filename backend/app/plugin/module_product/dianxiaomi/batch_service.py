import json
from collections import Counter, defaultdict

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.crud import StoreCRUD
from app.plugin.module_product.archive.crud import ItemCRUD
from app.plugin.module_product.capture.config import capture_settings
from app.plugin.module_product.capture.pool_model import CapturedProduct
from app.plugin.module_product.capture.pool_service import formal_product, product_data
from app.plugin.module_product.capture.schema import SessionScopeSchema
from app.plugin.module_product.capture.service import CaptureServiceUnavailable, _run, access, canonical_offer_url, entry, operation, status
from app.plugin.module_product.mapping.model import SourceModel
from . import listing

PLATFORMS = {"速卖通全托管": "aliexpress_full", "coupang": "coupang"}
LOGIN_SCOPE = SessionScopeSchema(platform="dianxiaomi", session_name="default-dianxiaomi")


async def _collector_call(action, call):
    try:
        return await _run(action, call, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)
    except CaptureServiceUnavailable as exc:
        raise CustomException(msg=f"{action}失败，暂时无法连接 Collector，请稍后重试") from exc


async def source_options(auth, db, keyword=""):
    search = {"active_status": 1}
    if keyword:
        search["title"] = ("like", keyword) if not keyword.isdigit() else None
    stmt = select(SourceModel)
    if keyword.isdigit():
        stmt = stmt.where(SourceModel.product_id == keyword)
    source_rows = (await db.scalars(stmt.order_by(SourceModel.id.desc()).limit(500))).all()
    item_ids = {row.sys_item_id for row in source_rows}
    items = await ItemCRUD(auth, db).get_list(search={**search, "sys_item_id": ("in", list(item_ids))}) if item_ids else []
    by_id = {item.sys_item_id: item for item in items}
    options = []
    for row in source_rows:
        if item := by_id.get(row.sys_item_id):
            options.append({"id": row.id, "title": item.title, "code": item.outer_id, "source_url": row.source_url})
    statement = select(CapturedProduct).where(CapturedProduct.is_deleted.is_(False))
    if keyword.isdigit():
        statement = statement.where(CapturedProduct.source_id == keyword)
    elif keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(CapturedProduct.title.contains(keyword) | CapturedProduct.code.ilike(pattern))
    rows = (await db.scalars(statement.order_by(CapturedProduct.id.desc()).limit(100))).all()
    formal_urls = {row["source_url"] for row in options}
    extra_rows = [row for row in rows if row.source_url not in formal_urls]
    product_ids = [row.source_id for row in extra_rows]
    linked_ids = set(await db.scalars(select(SourceModel.product_id).where(
        SourceModel.product_id.in_(product_ids)
    ))) if product_ids else set()
    pool_options = []
    for row in extra_rows:
        if row.source_id not in linked_ids:
            pool_options.append(product_data(row))
            continue
        try:
            formal = await formal_product(auth, db, row.source_id)
        except CustomException:
            continue
        if formal:
            source, item = formal
            pool_options.append({"id": source.id, "code": item.outer_id, "title": item.title,
                                 "source_url": row.source_url})
    return options[:100] + pool_options


async def eligible_shops(auth, db):
    stores = await StoreCRUD(auth, db).get_list(search={"status": 0}, order_by=[{"id": "asc"}])
    return [
        {"id": store.id, "name": store.store_name, "platform": platform}
        for store in stores
        if (platform := PLATFORMS.get(store.platform.strip().casefold())) and store.store_name.strip()
    ]


async def matched_shops(local_shops):
    catalog = await _collector_call("核对店小秘店铺", lambda client: client.request("GET", "dianxiaomi/shops", timeout=30))

    def key(shop):
        return shop["platform"], shop["name"].strip().casefold()

    local_counts = Counter(key(shop) for shop in local_shops)
    remote_names = defaultdict(list)
    for shop in catalog["shops"]:
        remote_names[key(shop)].append(shop["name"])
    matched = [
        {**shop, "target_name": remote_names[identity][0]}
        for shop in local_shops
        if local_counts[identity := key(shop)] == 1 and len(remote_names[identity]) == 1
    ]
    return matched, catalog["state"], catalog.get("unavailable_platforms", [])


async def submit_batch(auth, db, source_ids, store_ids, request_key, pool_ids=(), *, to_pending=False, sku_selections=None, redis=None):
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
    if any(store_id not in by_store for store_id in store_ids):
        raise CustomException(msg="所选店铺中有停用、不可访问或店小秘工作流暂不支持的店铺")
    shops = [by_store[store_id] for store_id in dict.fromkeys(store_ids)]
    if to_pending and any(shop["platform"] != "aliexpress_full" for shop in shops):
        raise CustomException(msg="保存到待发布请选择速卖通全托管店铺")
    if len({(shop["platform"], shop["name"].casefold()) for shop in shops}) != len(shops):
        raise CustomException(msg="所选店铺在同一平台下重名，请先核对店铺名称")
    matched, state, _ = await matched_shops(local_shops)
    if state != "ready":
        raise CustomException(msg="请先登录店小秘并核对可用店铺" if state == "needs_login" else "暂时无法核对店小秘店铺，请刷新后重试")
    by_store = {row["id"]: row for row in matched}
    if any(shop["id"] not in by_store for shop in shops):
        raise CustomException(msg="所选店铺未能在同一平台唯一匹配，请核对店名或店小秘授权")
    targets = []
    for shop in shops:
        name = by_store[shop["id"]]["target_name"]
        targets.append({"platform": shop["platform"], "name": name, "draft_name": name})
    by_source = {row.id: canonical_offer_url(row.source_url) for row in rows}
    by_pool = {row.id: canonical_offer_url(row.source_url) for row in pool_rows}
    payload = {
        "source_urls": list(dict.fromkeys([by_source[id_] for id_ in source_ids] + [by_pool[id_] for id_ in pool_ids])),
        "shops": targets,
    }
    if to_pending:
        source_refs = {by_pool[id_]: (id_, True) for id_ in pool_ids}
        source_refs.update({by_source[id_]: (id_, False) for id_ in source_ids})
        if sku_selections is None:
            prepared = await listing.prepare_batch(auth, db, source_refs, redis=redis)
        else:
            selections = {(row.id, row.from_pool): row.sku_codes for row in sku_selections}
            if len(selections) != len(sku_selections) or set(selections) != set(source_refs.values()):
                raise CustomException(msg="请为每件商品确认刊登 SKU，同一来源链接请只选择一次")
            prepared = await listing.prepare_batch(auth, db, source_refs, selections, redis=redis)
        payload["listings"] = {url: prepared[url] for url in payload["source_urls"]}
    limit = 256 * 1024 if to_pending else 8192
    if len(json.dumps(payload, ensure_ascii=False).encode()) > limit:
        raise CustomException(msg="本批数据超过 Collector 限额，请分批加入")
    return await _collector_call("加入店小秘工作流", lambda client: client.request(
        "POST", "dianxiaomi/jobs", json=payload, headers={"Idempotency-Key": f"dx:{auth.user.id}:{request_key}"}
    ))


async def queue_overview():
    return await _collector_call("读取店小秘队列", lambda client: client.request("GET", "dianxiaomi/queue"))


async def set_switch(enabled):
    return await _collector_call("修改店小秘开关", lambda client: client.request(
        "POST", "dianxiaomi/switch", json={"enabled": enabled}
    ))


async def batch_result(job_id):
    return await _collector_call("读取店小秘结果", lambda client: client.request("GET", f"dianxiaomi/jobs/{job_id}/result"))


async def login_status():
    return await status(LOGIN_SCOPE, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_access():
    return await access(LOGIN_SCOPE, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_progress(operation_id):
    return await operation(operation_id, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)


async def login_entry(operation_id):
    return await entry(operation_id, credentials_file=capture_settings().DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE)
