"""Run a bounded health check independently of the remote browser worker."""

import asyncio
import time

from redis.asyncio import Redis
from sqlalchemy import select

from app.config.setting import settings
from app.core.database import async_db_session, async_engine
from app.plugin.module_selection.research.model import CollectionPlanModel

from .reliability import flush, monitor


async def main():
    try:
        async with Redis.from_url(settings.REDIS_URI) as redis:
            async with async_db_session() as db:
                plan = CollectionPlanModel.__table__.c
                enabled = await db.scalar(select(plan.enabled).where(plan.id == 1))
            await monitor(redis, bool(enabled), int(time.time()))
            await flush(redis)
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
