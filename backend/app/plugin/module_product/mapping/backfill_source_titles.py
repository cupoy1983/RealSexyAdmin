"""Fill missing 1688 titles from saved Collector results, without collecting again."""

import argparse
import asyncio
import os
from itertools import batched

from sqlalchemy import select, update


async def backfill() -> tuple[int, int]:
    from app.core.database import async_db_session
    from app.plugin.module_product.capture.service import _client
    from app.plugin.module_product.mapping.model import SourceModel

    sources = SourceModel.__table__
    missing = sources.c.title.is_(None)
    async with async_db_session() as db:
        offer_ids = list(await db.scalars(select(sources.c.product_id).where(missing).distinct()))
    if not offer_ids:
        return 0, 0

    filled = 0
    async with _client() as collector:
        for batch in batched(offer_ids, 100):
            titles = await collector.current_product_titles(list(batch))
            async with async_db_session() as db, db.begin():
                for offer_id in batch:
                    title = titles.get(offer_id)
                    if isinstance(title, str) and title.strip():
                        await db.execute(update(sources).where(
                            sources.c.product_id == offer_id, missing,
                        ).values(title=title.strip()[:1000]))
                        filled += 1
    return filled, len(offer_ids) - filled


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", required=True, choices=("dev", "prod"))
    args = parser.parse_args()
    os.environ["ENVIRONMENT"] = args.env
    saved, missing = asyncio.run(backfill())
    print(f"补齐 {saved} 个来源商品标题，{missing} 个来源商品暂无可用缓存标题")
