"""Review an existing product without changing its category or codes."""

import asyncio
from contextlib import suppress

from redis.exceptions import LockNotOwnedError
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_product.capture.batch_review import classify
from app.plugin.module_product.capture.pool_model import CapturedProduct, ProductCategoryReview
from app.plugin.module_product.capture.pool_service import categories
from app.plugin.module_product.dianxiaomi_workflow import PLATFORM_CATEGORY_MISMATCH


async def review_row(db, product_id):
    return await db.get(ProductCategoryReview, product_id)


async def set_review(db, product_id, state, reason, *, resolution=None):
    review = await review_row(db, product_id)
    if review is None:
        review = ProductCategoryReview(product_id=product_id)
        db.add(review)
    review.state, review.reason, review.resolution = state, reason[:512], resolution
    review.review_complete = state == "reviewed"
    return review


async def resolve(db, product_id, note):
    review = await review_row(db, product_id)
    if review is None or review.state != "abnormal":
        return False
    review.state, review.resolution = "reviewed", note
    review.review_complete = True
    return True


async def active_product(db, product_id, *, lock=False):
    query = select(CapturedProduct).where(
        CapturedProduct.id == product_id, CapturedProduct.is_deleted.is_(False),
    )
    return await db.scalar(query.with_for_update() if lock else query)


async def confirm_current(db, product_id):
    if not await active_product(db, product_id, lock=True):
        raise CustomException(msg="产品库商品不存在或已删除")
    if not await resolve(db, product_id, "人工确认原类目正确"):
        raise CustomException(msg="商品当前没有待处理的类目异常，请刷新列表")


async def mark_platform_mismatch(db, product_id, revision, *, historical=False):
    product = await active_product(db, product_id, lock=True)
    if product is None or product.category_revision != revision:
        return False
    review = await review_row(db, product_id)
    if historical and review is not None:
        return False
    if review and review.state == "abnormal":
        if PLATFORM_CATEGORY_MISMATCH not in review.reason.splitlines():
            note = review.reason[:512 - len(PLATFORM_CATEGORY_MISMATCH) - 1]
            review.reason = f"{note}\n{PLATFORM_CATEGORY_MISMATCH}"
        return False
    await set_review(db, product_id, "abnormal", PLATFORM_CATEGORY_MISMATCH, resolution=review.resolution if review else None)
    return True


async def backfill_history(db, after):
    from app.plugin.module_product.dianxiaomi.batch_service import _collector_call
    from app.plugin.module_product.dianxiaomi_workflow import CategoryReviewReference

    page = await _collector_call("读取历史类目异常", lambda client: client.request(
        "POST", "dianxiaomi/category-history", json={"after": after},
    ))
    marked = 0
    for raw in page["items"]:
        record = CategoryReviewReference.model_validate(raw)
        if await mark_platform_mismatch(db, record.product_id, record.revision, historical=True):
            marked += 1
    return {"marked": marked, "next_after": page["next_after"]}


def _catalog_names(options):
    return {cat["code"]: " > ".join(node["name"] for node in cat["path"]) for cat in options}


async def review_product(product_id, redis):
    lock = redis.lock(f"product-library:category-review:{product_id}", timeout=200)
    if not await lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "该商品正在复核"}
    try:
        return await _review_product(product_id)
    finally:
        with suppress(LockNotOwnedError):
            await lock.release()


async def _review_product(product_id):
    from app.plugin.module_product.dianxiaomi.listing import CategoryChoiceError

    async with async_db_session() as db:
        product = await active_product(db, product_id)
        if product is None:
            raise CustomException(msg="产品库商品不存在或已删除")
        review = await review_row(db, product_id)
        if review and review.review_complete:
            return {"status": "skipped", "reason": "该商品已复核"}
        category, revision, title, snapshot = product.category_code, product.category_revision, product.title, product.snapshot
        catalog = _catalog_names(await categories(db, include_path=True))
    if not catalog:
        return {"status": "unresolved", "reason": "没有已启用的产品库末级类目"}
    try:
        selected = await asyncio.wait_for(classify({"result": snapshot, "patch": {"title": title}}, catalog), timeout=150)
    except CategoryChoiceError as exc:
        if exc.reason_code != "no_match":
            return {"status": "unresolved", "reason": exc.msg}
        selected = None
    except TimeoutError:
        return {"status": "unresolved", "reason": "AI 类目复核超时"}
    except CustomException as exc:
        return {"status": "unresolved", "reason": exc.msg}

    async with async_db_session() as db, db.begin():
        current = await active_product(db, product_id, lock=True)
        if (not current or current.category_revision != revision or current.title != title
                or current.category_code != category or current.snapshot != snapshot):
            return {"status": "skipped", "reason": "商品资料已变化，请刷新后复核"}
        previous = await review_row(db, product_id)
        if previous and previous.review_complete:
            return {"status": "skipped", "reason": "该商品已复核"}
        if selected == category:
            if previous and previous.state == "abnormal":
                previous.review_complete = True
                return {"status": "abnormal", "reason": "AI 判定库内类目正常，店小秘异常仍待人工处理"}
            reason = "AI 判定当前产品库类目正常"
            await set_review(db, product_id, "reviewed", reason)
            return {"status": "reviewed", "reason": reason}
        if selected is not None and selected not in catalog:
            return {"status": "unresolved", "reason": "AI 返回的类目不在启用的末级类目中"}
        if selected is None:
            reason = "AI 判定商品用途与当前启用的产品库末级类目均不符，请人工核对"
        else:
            reason = f"AI 根据商品名称及规格建议「{catalog[selected]}」，与当前产品库类目不符"
        if previous and previous.state == "abnormal" and PLATFORM_CATEGORY_MISMATCH in previous.reason:
            reason = f"{PLATFORM_CATEGORY_MISMATCH}\n{reason}"
        await set_review(db, product_id, "abnormal", reason, resolution=previous.resolution if previous else None)
        return {"status": "abnormal", "reason": reason}
