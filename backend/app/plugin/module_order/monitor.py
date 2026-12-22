"""同步健康状态按任务存储。系统通知失败只重发消息，不重新执行同步。"""

from functools import wraps
from math import ceil

from redis.asyncio import Redis

from app.config.setting import settings
from app.core.database import async_db_session
from app.core.logger import logger
from app.plugin.infra.integration.dingtalk_ai_notifications import load_ai_notification_config, send_ai_group_notice

from .model import OrderConfigModel
from .notification import notice_settings, routing
from .service import utcnow


def update(row, task, failed, *, immediate=False):
    health = dict(row.sync_health or {})
    tasks = dict(health.get("tasks", {}))
    previous = tasks.get(task, {})
    count = previous.get("failures", 0) + 1 if failed else 0
    alarm = bool(failed and (immediate or count >= 3 or previous.get("alarm")))
    messages = list(health.get("pending", []))
    if alarm and not previous.get("alarm"):
        messages.append(f"{task}授权失效，请检查快麦授权" if immediate else f"{task}连续失败 3 次，请检查同步")
    if not failed and previous.get("alarm"):
        messages.append(f"{task}已恢复")
    tasks[task] = {"failures": count, "alarm": alarm, "checked": utcnow().isoformat()}
    row.sync_health = {**health, "tasks": tasks, "pending": messages}


def expiration(row, now):
    health = dict(row.sync_health or {})
    messages = list(health.get("pending", []))
    expires = row.cli_expires_at
    days = ceil((expires - now).total_seconds() / 86400) if expires else None
    milestone = next((n for n in (0, 1, 7, 30) if days is not None and days <= n), None)
    marker = [expires.isoformat(), milestone] if milestone is not None else None
    old = health.get("expiry")
    if old and old[1] == 0 and expires and expires > now:
        messages.append("快麦 CLI 授权到期时间已更新，请核对同步状态")
    if marker and marker != old:
        messages.append("快麦 CLI 授权已到期" if milestone == 0 else f"快麦 CLI 授权将在 {days} 天内到期，请管理员续期")
    row.sync_health = {**health, "expiry": marker, "pending": messages}


async def flush_alerts(redis):
    async with async_db_session() as db, db.begin():
        row = await db.get(OrderConfigModel, 1, with_for_update=True)
        if not row:
            return
        expiration(row, utcnow())
        route = routing(row)
        pending = row.sync_health["pending"]
        if (not pending or not notice_settings().ORDER_DINGTALK_NOTIFY_ENABLED
                or not route.system or route.system == route.business):
            return
        try:
            config = load_ai_notification_config(required=True)
            if not config or config.conversation_id != route.system:
                return
            await send_ai_group_notice(redis, config, "订单中心系统提醒\n" + "\n".join(pending[:12]))
        except Exception as exc:
            logger.warning("系统异常群提醒待重发，类型 {}", type(exc).__name__)
            return
        row.sync_health = {**row.sync_health, "pending": pending[12:]}


async def report(task, failed, immediate=False):
    try:
        async with async_db_session() as db, db.begin():
            row = await db.get(OrderConfigModel, 1, with_for_update=True)
            if not row:
                return
            update(row, task, failed, immediate=immediate)
            pending = bool(row.sync_health["pending"])
        if pending:
            redis = Redis.from_url(settings.REDIS_URI)
            try:
                await flush_alerts(redis)
            finally:
                await redis.aclose()
    except Exception as exc:
        logger.warning("同步健康记录异常，类型 {}", type(exc).__name__)


def watch(task):
    def decorate(fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                await report(task, True, "授权失效" in str(getattr(exc, "msg", "")))
                raise
            if result != "skipped":
                await report(task, result in ("failed", "auth"), result == "auth")
            return result
        return run
    return decorate
