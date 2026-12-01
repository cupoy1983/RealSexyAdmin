"""商品发布阶段耗时，不记录商品内容或调用凭据。"""
from functools import wraps
from time import perf_counter

from app.core.logger import logger


def timed(stage):
    def decorate(func):
        @wraps(func)
        async def wrapped(*args, **kwargs):
            started = perf_counter()
            success = False
            try:
                result = await func(*args, **kwargs)
                success = True
                return result
            finally:
                logger.info("商品阶段耗时 stage={} total_ms={} success={}", stage, round((perf_counter() - started) * 1000), success)
        return wrapped
    return decorate
