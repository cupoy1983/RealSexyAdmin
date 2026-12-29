"""Prepare product-library data from the latest source and saved edits."""

from copy import deepcopy
from math import isfinite

from app.core.exceptions import CustomException
from ..library.identity import sku_cost


def variant_key(variant, variants):
    identifier = variant.get("source_sku_id")
    if identifier:
        return f"id:{identifier}"
    name = variant.get("spec_key") or "默认"
    if sum((row.get("spec_key") or "默认") == name for row in variants) != 1:
        raise CustomException(msg="来源规格缺少唯一标识")
    return f"name:{name}"


def positive_inventory(quantity):
    try:
        count = float(quantity)
        return isfinite(count) and count > 0
    except (ValueError, TypeError):
        return False


def prepare(row, catalog):
    if row["state"] not in {"ready", "importing"}:
        raise CustomException(msg="商品已处理，请刷新列表")
    snapshot = deepcopy(row["result"])
    if not snapshot:
        raise CustomException(msg="缺少本地采集结果")
    patch = row["patch"]
    title = patch.get("title") or snapshot.get("title")
    category = patch.get("category_code")
    if not title or category not in catalog:
        raise CustomException(msg="请填写商品名称并选择已启用的末级采集类目")
    sku = snapshot.setdefault("sku", {})
    variants = sku.get("variants") or [{"available_quantity_raw": snapshot.get("available_quantity_raw")}]
    edits = patch.get("sku_edits") or {}
    retained = []
    for variant in variants:
        if not positive_inventory(variant.get("available_quantity_raw")):
            continue
        edit = edits.get(variant_key(variant, variants), {})
        if edit.get("excluded"):
            continue
        if edit.get("name"):
            variant["library_name"] = edit["name"]
        if "weight" in edit:
            variant["library_weight"] = edit["weight"]
        if edit.get("price") is not None:
            variant["price"] = edit["price"]
        if sku_cost(variant.get("price"), snapshot) is None:
            raise CustomException(msg=f"缺少有效成本价：{variant.get('spec_key') or '默认'}")
        retained.append(variant)
    if not retained:
        raise CustomException(msg="没有可入库的有货规格")
    sku["variants"] = retained
    return title, category, snapshot


async def classify(row, catalog):
    from ..dianxiaomi.listing import CategoryChoiceError, _english_content

    if not catalog or not row["result"]:
        return None
    snapshot = row["result"]
    title = row["patch"].get("title") or snapshot.get("title") or ""
    variants = [str(item.get("spec_key") or "") for item in snapshot.get("sku", {}).get("variants", [])]
    keys = list(catalog)
    choices = [{"leaf_id":str(index+1), "path":catalog[key]} for index,key in enumerate(keys)]
    try:
        choice = await _english_content(title,variants,[],category_choices=choices)
    except CategoryChoiceError as exc:
        if not snapshot.get("images") or exc.reason_code != "insufficient_info":
            raise
        choice = await _english_content(title,variants,snapshot["images"][:1],category_choices=choices)
    return keys[int(choice["leaf_id"])-1]



async def process_import(call, ticket):
    from app.core.base_schema import AuthSchema
    from app.core.database import async_db_session
    from .pool_service import categories, save_product
    from .pool_model import CapturedProduct
    from sqlalchemy import select

    row = await call("review", {"id": ticket["item_id"]})
    state, reason = "succeeded", None
    try:
        async with async_db_session() as db, db.begin():
            offer = row["url"].rsplit("/",1)[-1].removesuffix(".html")
            current = await db.scalar(select(CapturedProduct).where(
                CapturedProduct.source_id == offer, CapturedProduct.is_deleted.is_(False),
            ))
            if current:
                state = "skipped"
            else:
                if row["version"] != ticket["version"] or row["source_job_id"] != ticket["source_job_id"]:
                    raise CustomException(msg="来源资料或人工编辑已更新，请重新预检")
                catalog = {option["code"] for option in await categories(db)}
                title, category, snapshot = prepare(row,catalog)
                result = await save_product(AuthSchema(),db,url=row["url"],category_code=category,
                                            title=title,prepared_snapshot=snapshot)
                if result.get("reused"):
                    state = "skipped"
    except CustomException as exc:
        state, reason = "failed", exc.msg
    except Exception:
        from app.core.logger import logger

        logger.exception("1688 批量入库商品处理失败，待处理记录 {}",ticket["item_id"])
        state, reason = "failed", "保存产品库失败，请检查后端日志后重试"
    await call("import-result",{
        "import_id":ticket["import_id"],"item_id":ticket["item_id"],"lease_token":ticket["lease_token"],
        "state":state,"reason":reason,
    })


async def serve_batch_processing(app, call):
    import asyncio

    from app.core.logger import logger
    from app.plugin.infra.integration.dingtalk_ai_notifications import load_ai_notification_config, send_ai_group_notice
    from .config import capture_settings

    if not capture_settings().CAPTURE_SESSION_CREDENTIALS_FILE:
        return
    while True:
        try:
            ticket = await call("claim-import", {})
            if ticket:
                await process_import(call,ticket)
            config = load_ai_notification_config()
            redis = getattr(app.state,"redis",None)
            if config and redis:
                notice = await call("claim-notice", {})
                if notice:
                    await send_ai_group_notice(redis,config,notice["message"])
                    await call("ack-notice",{"id":notice["id"]})
            await asyncio.sleep(0.2 if ticket else 5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("1688 批量后台暂时不可用，错误类型 {}",type(exc).__name__)
            await asyncio.sleep(15)
