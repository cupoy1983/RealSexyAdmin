import json
import time

from redis.exceptions import LockNotOwnedError, RedisError

from app.core.logger import logger
from app.plugin.infra.integration.dingtalk_ai_notifications import load_ai_notification_config, send_ai_group_notice

PREFIX = "selection:collector:reliability"
QUEUE = f"{PREFIX}:notices"
LAST_SEEN = f"{PREFIX}:last-seen"
FIRST_CHECK = f"{PREFIX}:first-check"
OUTAGE = f"{PREFIX}:outage"
OFFLINE_SECONDS = 600


async def record_alive(redis):
    try:
        await redis.set(LAST_SEEN, int(time.time()))
    except RedisError:
        logger.warning("选品执行器在线时间写入失败")


async def enqueue(redis, event, content):
    member = json.dumps([event, content], ensure_ascii=False, separators=(",", ":"))
    if not await redis.exists(f"{PREFIX}:sent:{event}"):
        await redis.zadd(QUEUE, {member: int(time.time())}, nx=True)
    return member


async def deliver(redis, member):
    event, content = json.loads(member)
    sent_key = f"{PREFIX}:sent:{event}"
    lock = redis.lock(f"{PREFIX}:send:{event}", timeout=120, blocking=False)
    if not await lock.acquire():
        return
    try:
        due = await redis.zscore(QUEUE, member)
        if due is None or due > int(time.time()):
            return
        if not await redis.exists(sent_key):
            try:
                config = load_ai_notification_config()
                if config is None:
                    raise ValueError("DingTalk configuration unavailable")
                receipt = await send_ai_group_notice(redis, config, content)
                if not receipt:
                    raise ValueError("DingTalk acknowledgement missing")
            except Exception as exc:
                logger.warning(f"选品钉钉发送失败：{event}，{type(exc).__name__}，稍后补发")
                await redis.zadd(QUEUE, {member: int(time.time()) + 60}, xx=True)
                return
            await redis.set(sent_key, "1", ex=30 * 86400)
            logger.info(f"选品钉钉发送成功：{event}，已收到平台回执")
        await redis.zrem(QUEUE, member)
    finally:
        try:
            await lock.release()
        except LockNotOwnedError:
            logger.warning(f"选品钉钉发送锁已过期：{event}")


async def first_failure(redis, task_id, run_id, reason):
    if reason == "assistance_local_error":
        return await enqueue(
            redis, f"batch:{task_id}:{run_id}:assistance-error",
            f"选品人工验证协助故障｜任务 {task_id}，批次 {run_id}。"
            "租约有效时恢复原浏览器的验证画面，仍需人工完成验证。",
        )
    return await enqueue(
        redis, f"batch:{task_id}:{run_id}:first",
        f"选品采集首次失败｜任务 {task_id}，批次 {run_id}，{reason}。"
        "若租约有效，将等待至少 5 分钟后在同批次重试一次。",
    )


async def monitor(redis, enabled, now):
    if not enabled:
        await redis.delete(FIRST_CHECK, OUTAGE)
        return
    await redis.set(FIRST_CHECK, now, nx=True)
    first = int(await redis.get(FIRST_CHECK) or now)
    last_seen = int(await redis.get(LAST_SEEN) or 0)
    last = max(last_seen, first)
    outage = await redis.get(OUTAGE)
    if now - last >= OFFLINE_SECONDS and not outage:
        await enqueue(redis, f"offline:{last}", "选品执行器离线｜已连续 10 分钟未收到认证轮询或心跳，请检查执行器和网络。")
        await redis.set(OUTAGE, last)
    elif outage and now - last_seen < OFFLINE_SECONDS:
        episode = int(outage)
        await enqueue(redis, f"online:{episode}", "选品执行器恢复在线｜后台已重新收到认证轮询或心跳。")
        await redis.delete(OUTAGE)


async def flush(redis):
    members = await redis.zrangebyscore(QUEUE, "-inf", int(time.time()), start=0, num=50)
    for member in members:
        await deliver(redis, member)
