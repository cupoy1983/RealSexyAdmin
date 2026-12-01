"""沿用系统定时任务，在调度器主循环同步完整映射副本。"""
import asyncio

from redis.asyncio import Redis

from app.config.setting import settings

from . import mirror


async def daily_sync():
    redis = Redis.from_url(settings.REDIS_URI)
    try:
        return await mirror.sync(redis, force=True)
    finally:
        await redis.aclose()


def run_daily_sync():
    from app.core.ap_scheduler import scheduler
    loop = scheduler._eventloop
    if loop is None or loop.is_closed():
        raise RuntimeError("调度器主事件循环不可用，映射同步未执行")
    future = asyncio.run_coroutine_threadsafe(daily_sync(), loop)
    try:
        return future.result(timeout=210)
    except TimeoutError:
        future.cancel()
        raise
