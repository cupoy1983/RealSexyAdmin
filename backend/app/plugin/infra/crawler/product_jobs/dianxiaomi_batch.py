"""在本机队列完成去重后，批量认领并按店铺编辑。"""
import asyncio
import logging

from app.plugin.module_product.dianxiaomi_workflow import (
    ClaimResult, ListingIssue, PageOperationFailed, PageResultUnknown, _save_and_verify,
)



async def _capture_batch(pages, urls, shops):
    stage = "批量采集认领"
    log = logging.getLogger(__name__)
    log.warning("dx job=%s step=%s offers=%s shops=%d", pages.job_id,
                stage, [u.split("/")[-1] for u in urls], len(shops))
    page = getattr(pages.pages, "page", None)
    before = await pages.screenshots.before(page)
    try:
        pages.report(stage + "中")
        await asyncio.wait_for(pages.pages.capture_many(urls, tuple(shops)), 180)
    except PageOperationFailed as exc:
        await pages.screenshots.failed(page, stage, before)
        # No submission took place. Never edit a possibly unrelated old draft.
        return str(exc)[:180] or "未提交采集"
    except (PageResultUnknown, TimeoutError) as exc:
        await pages.screenshots.failed(page, stage, before)
        # The click may have succeeded. Read back each pair without resubmitting.
        for url in urls:
            for shop in shops:
                pages.errors.setdefault((url, shop), {})[stage] = str(exc)[:180] or "批量认领超时"
    pages.submitted.update((url, shop) for url in urls for shop in shops)
    return None


async def process_grouped(pages, listings, shops):
    urls = list(listings)
    if error := await _capture_batch(pages, urls, shops):
        return [ClaimResult(url, shop, "failed", issues=(
            {"field": "批量采集认领", "message": error},))
            for shop in shops for url in urls]
    results = []
    previous = None
    for i, shop in enumerate(shops, 1):
        for n, (url, prepared) in enumerate(listings.items(), 1):
            if previous is not None:
                await asyncio.sleep(15 if previous == shop else 30)
            previous = shop
            pages.position = f"商品 {n}/{len(urls)}，店铺 {i}/{len(shops)}"
            try:
                record = await pages.find_claim(url, shop)
            except (PageOperationFailed, PageResultUnknown) as exc:
                pages.errors.setdefault((url, shop), {})["目标采集箱回查"] = str(exc)[:180]
                record = None
            if not record:
                results.append(ClaimResult(url, shop, "check_required"))
                continue
            if prepared.listing is None:
                issues = prepared.issues or [ListingIssue(field="刊登资料")]
                result = ClaimResult(url, shop, "missing_fields", record, tuple(x.model_dump() for x in issues))
            else:
                claim = ClaimResult(url, shop, "existing", record)
                try:
                    result = await _save_and_verify(pages, claim, prepared.listing, prepared.issues, reuse=True)
                except (TimeoutError, PageOperationFailed, PageResultUnknown) as exc:
                    pages.errors.setdefault((url, shop), {})["保存回查"] = str(exc)[:180] or "保存回查超时"
                    result = ClaimResult(url, shop, "check_required", record)
            results.append(result)
    return results
