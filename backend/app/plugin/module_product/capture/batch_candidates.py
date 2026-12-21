"""Validate and classify 1688 links before they enter the capture queue."""
from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_product.mapping.model import SourceModel
from .pool_model import CapturedProduct
from .service import canonical_offer_url


def parse_links(text):
    urls = []
    invalid = []
    seen = set()
    duplicates = 0
    for line, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        try:
            url = canonical_offer_url(raw)
        except CustomException:
            invalid.append(line)
            continue
        if url in seen:
            duplicates += 1
            continue
        urls.append(url)
        seen.add(url)
    return urls, invalid, duplicates


async def exclude_archived(db, urls):
    by_offer = {url.rsplit("/", 1)[-1].removesuffix(".html"): url for url in urls}
    excluded = set()
    ids = list(by_offer)
    for offset in range(0, len(ids), 500):
        group = ids[offset:offset + 500]
        archived = await db.scalars(select(CapturedProduct.source_id).where(
            CapturedProduct.source_id.in_(group), CapturedProduct.is_deleted.is_(False),
        ))
        linked = await db.scalars(select(SourceModel.product_id).where(SourceModel.product_id.in_(group)))
        excluded.update(archived)
        excluded.update(linked)
    return [url for offer, url in by_offer.items() if offer not in excluded]
