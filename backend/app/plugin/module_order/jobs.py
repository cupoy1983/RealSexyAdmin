"""销售、退款、采购预检及每日复核的独立调度。"""
import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, timedelta
from os import getenv
from traceback import extract_tb

from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from redis.asyncio import Redis
from redis.exceptions import LockError
from sqlalchemy import select

from app.config.setting import settings
from app.core.database import async_db_session
from app.core.logger import logger
from app.plugin.module_ecommerce.fic_order.model import FicOrderModel
from app.plugin.module_ecommerce.fic_order.purchase_sync import (
    due_purchase_orders, due_shipment_orders, due_unpaid_purchases, sync_purchase_payment, sync_purchases_for_order,
)
from app.plugin.module_ecommerce.fic_order.refund_sync import CHINA, checkpoint, sync_refunds

from . import ali_dispatch, native_draft, purchase_returns, self_audit
from .archive_plan import category_root, preparation_enabled
from .group_stream import stream_lifespan
from .model import OrderConfigModel, PurchaseAttemptModel, SourceOrderModel
from .monitor import flush_alerts, watch
from .notification import notify_mapping_changes, notify_mobile_conflicts
from .notification import current_route, notify_aftersales, notify_cancel_review, notify_one, notify_unpaid, pending_ids, routing
from .preflight import candidates as preflight_candidates
from .preflight import preflight_one
from .preparation import candidates, prepare_order
from .purchase_cancellation import cancel_one, cancellation_candidates
from .reconciliation import OrderReconciliation, pending_intents
from .service import OrderService, retry_preparation, utcnow

JOB_ID = "order_source_sync"
# 沿用原设置键，保留已保存的本机轮询间隔。
POLL_INTERVAL_KEY = "order:test_poll:seconds"
POLL_CADENCE_KEY = "order:test_poll:last_cycle"
POLL_LOCK_KEY = "order:polling:running"
POLL_LOCK_SECONDS = 45
POLL_RENEW_SECONDS = 10


async def custom_poll_cycle(seconds=None):
    """复用同步、预检和提交入口，各阶段保留原有权限与防重检查。"""
    age = timedelta(seconds=seconds) if seconds else None
    for name, job, kwargs in (
        ("销售同步", sync_orders, {}),
        ("退款同步", sync_sales_refunds, {}),
        ("采购校验", preflight_orders, {}),
        ("自发审单", audit_orders, {}),
        ("代发回查", dispatch_orders, {}),
        ("采购跟踪", sync_purchases, {"age": age}),
    ):
        try:
            await job(**kwargs)
        except Exception as exc:
            frames = extract_tb(exc.__traceback__)
            logger.warning("自定义轮询的{}阶段失败，类型 {}，位置 {}", name, type(exc).__name__,
                           " > ".join(f"{frame.name}:{frame.lineno}" for frame in frames[-4:]))


async def run_locked_poll(lock, seconds=None):
    """轮询运行中续约，进程异常退出时由短租约释放。"""
    cycle = asyncio.create_task(custom_poll_cycle(seconds))
    try:
        while not cycle.done():
            done, _ = await asyncio.wait({cycle}, timeout=POLL_RENEW_SECONDS)
            if not done:
                await lock.extend(POLL_LOCK_SECONDS, replace_ttl=True)
        await cycle
    finally:
        if not cycle.done():
            cycle.cancel()
            with suppress(asyncio.CancelledError):
                await cycle


async def custom_poll_loop():
    redis = Redis.from_url(settings.REDIS_URI)
    try:
        while True:
            try:
                seconds = await redis.get(POLL_INTERVAL_KEY)
                if seconds:
                    async with redis.lock(POLL_LOCK_KEY, timeout=POLL_LOCK_SECONDS, blocking_timeout=0) as lock:
                        if await redis.set(POLL_CADENCE_KEY, "1", nx=True, ex=int(seconds)):
                            await run_locked_poll(lock, int(seconds))
            except LockError:
                pass  # 另一个进程正在执行轮询。
            except Exception as exc:
                logger.warning("订单自定义轮询失败，类型 {}", type(exc).__name__)
            await asyncio.sleep(2)
    finally:
        await redis.aclose()


async def regular_poll(job_id):
    async with Redis.from_url(settings.REDIS_URI) as redis:
        if await redis.exists(POLL_INTERVAL_KEY):
            return
    jobs = {JOB_ID: sync_orders, "order_refund_sync": sync_sales_refunds,
            "order_dropship_preflight": preflight_orders, "order_purchase_sync": sync_purchases}
    await jobs[job_id]()
    if job_id == "order_refund_sync":
        await audit_orders()


@watch("自发审单")
async def audit_orders():
    return await self_audit.run_batch()


@asynccontextmanager
async def order_lifespan(app):
    # 固定可信函数注册到既有共享调度器；不运行可编辑代码块，不放宽代码执行开关。
    from app.core.ap_scheduler import scheduler

    trigger = OrTrigger([
        CronTrigger(hour="9-16", minute="*/10", timezone=CHINA),
        CronTrigger(hour=17, minute="0,10,20,30", timezone=CHINA),
        CronTrigger(hour="0-8,18-23", minute=0, timezone=CHINA),
    ])
    for key, name in (
        (JOB_ID, "订单中心来源订单同步"),
        ("order_refund_sync", "订单中心销售退款同步"),
        ("order_purchase_sync", "订单中心采购付款与售后回查"),
    ):
        scheduler.add_job(regular_poll, trigger, args=[key], id=key,
                          name=name, executor="default", jobstore="default",
                          coalesce=True, max_instances=1, replace_existing=True, misfire_grace_time=300)
    # 补档与采购复用同批订单，避免旧定时任务与自定义轮询竞争。
    if scheduler.get_job("order_dropship_prepare", jobstore="default") is not None:
        scheduler.remove_job("order_dropship_prepare", jobstore="default")
    scheduler.add_job(regular_poll, "cron",
                      args=["order_dropship_preflight"], minute="2,12,22,32,42,52", timezone=CHINA,
                      id="order_dropship_preflight", name="订单中心整单采购预检", executor="default",
                      jobstore="default", coalesce=True, max_instances=1, replace_existing=True, misfire_grace_time=300)
    for job, key in ((review_orders, "order_source_review"), (review_refunds, "order_refund_review")):
        scheduler.add_job(job, "cron", hour="3-5", minute="*/15", timezone=CHINA, id=key,
                          executor="default", jobstore="default", coalesce=True, max_instances=1,
                          replace_existing=True, misfire_grace_time=300)
    scheduler.add_job(notify_orders, "interval", minutes=10, id="order_exception_notice", name="订单中心暂停异常通知",
                      executor="default", jobstore="default", coalesce=True, max_instances=1,
                      replace_existing=True, misfire_grace_time=300)
    scheduler.add_job(dispatch_orders, "interval", seconds=15, id="order_ali_dispatch", name="快麦代发与交易回执",
                      executor="default", jobstore="default", coalesce=True, max_instances=1,
                      replace_existing=True, misfire_grace_time=30)
    poll = asyncio.create_task(custom_poll_loop())
    try:
        async with stream_lifespan():
            yield
    finally:
        poll.cancel()
        with suppress(asyncio.CancelledError):
            await poll


async def dispatch_orders(preferred_sid=None):
    """只允许刚提交本地意图的任务发出一次请求，重启后只查询。"""
    async with async_db_session() as db, db.begin():
        work = await ali_dispatch.next_work(db, preferred_sid) if preferred_sid else await ali_dispatch.next_work(db)
        if not work:
            return
        action, sid, attempt_id = work
        if action == "poll":
            if not await ali_dispatch.poll(db, sid, attempt_id):
                return
        else:
            reserved = await ali_dispatch.reserve(db, sid)
            if not reserved:
                return
            attempt_id, body = reserved
            if body is None:
                action = "poll"
    if action == "poll":
        try:
            async with asyncio.timeout(120), async_db_session() as db, db.begin():
                await OrderReconciliation(db).recover_intent(sid, immediate=True)
        except Exception as exc:
            logger.warning("交易回执核对未完成，类型 {}", type(exc).__name__)
            async with async_db_session() as db, db.begin():
                await OrderReconciliation(db).pause_unknown(sid)
        return
    try:
        await ali_dispatch.submit(body)
    except Exception as exc:
        logger.warning("快麦代发受理结果未知，仅回查买家交易，类型 {}", type(exc).__name__)
    async with async_db_session() as db, db.begin():
        attempt = await db.get(PurchaseAttemptModel, attempt_id, with_for_update=True)
        if attempt and attempt.state == "ali_sending":
            attempt.state = "ali_pending"


@watch("销售同步")
async def sync_orders():
    redis = Redis.from_url(settings.REDIS_URI)
    try:
        end = utcnow()
        outcome = None
        for _ in range(8):
            async with async_db_session() as db, db.begin():
                service = OrderService(db)
                result = await service.sync(redis, now=end)
                config = await service.config()
                if result.get("skipped"):
                    outcome = "skipped"
                    break
                if config.sync_cursor >= end:
                    break
        shipment = await sync_sales_shipments()
        return shipment or outcome
    finally:
        await redis.aclose()


@watch("退款同步")
async def sync_sales_refunds():
    end = utcnow()
    changed = set()
    for _ in range(8):
        async with async_db_session() as db, db.begin():
            config = await OrderService(db).config()
            if config.payment_start is None or config.payment_start > end:
                return "skipped"
            await sync_refunds(db, config.payment_start, end, changed_orders=changed)
            progress = await checkpoint(db, "refund")
            if progress.completed_through is None or progress.completed_through >= end:
                break
    # 工单提交后即复核，避免并行的采购轮询先跑完，又等一个周期。
    if changed:
        async with async_db_session() as db:
            ids = list(await db.scalars(select(FicOrderModel.id).join(
                PurchaseAttemptModel, PurchaseAttemptModel.active_sid == FicOrderModel.sid,
            ).where(FicOrderModel.id.in_(changed),
                    PurchaseAttemptModel.state == "purchased", PurchaseAttemptModel.platform_order_id.is_not(None))))
        if ids:
            return await sync_purchase_batch(ids, utcnow())


async def sync_sales_shipments():
    # 销售增量先提交，再读采购接口。平台暂未回写物流时，后续销售轮询仍能找到缺口。
    now = utcnow()
    outcome = None
    cursor = 0
    while True:
        async with async_db_session() as db:
            ids = await due_shipment_orders(db, after=cursor)
        if not ids:
            return outcome
        batch = await sync_purchase_batch(ids, now, shipment=True)
        outcome = batch or outcome
        cursor = ids[-1]


async def sync_pending_payments(now, age):
    cursor = ""
    outcome = "skipped"
    while True:
        async with async_db_session() as db:
            rows = await due_unpaid_purchases(db, now, age, after=cursor)
        if not rows:
            return outcome
        for key, order_id in rows:
            try:
                async with asyncio.timeout(120), async_db_session() as db, db.begin():
                    payment = await sync_purchase_payment(db, key, order_id, now, age)
                    if payment:
                        await purchase_returns.recheck_pending_price(db, *payment)
                if outcome == "skipped":
                    outcome = None
            except Exception as exc:
                if outcome != "auth":
                    outcome = "auth" if "授权失效" in str(getattr(exc, "msg", "")) else "failed"
                logger.warning("1688 待付款交易回查未完成，类型 {}", type(exc).__name__)
            cursor = key


@watch("采购同步")
async def sync_purchases(*, age=None):
    now = utcnow()
    local = now.replace(tzinfo=UTC).astimezone(CHINA)
    night = local.hour < 9 or local.hour > 17
    age = age or (timedelta(hours=1) if night else timedelta(minutes=10))
    async with async_db_session() as db:
        ids = await due_purchase_orders(db, now, age=age)
        intents = await pending_intents(db, now)
        drafts = await native_draft.interrupted(db, now)
    for sid, attempt_id in drafts:
        await reconcile_draft(sid, attempt_id)
    for sid in intents:
        try:
            async with asyncio.timeout(120), async_db_session() as db, db.begin():
                await OrderReconciliation(db).recover_intent(sid)
        except Exception as exc:
            logger.warning("采购执行意图回查暂未完成，类型 {}", type(exc).__name__)
            async with async_db_session() as db, db.begin():
                await OrderReconciliation(db).pause_unknown(sid)
    payment = await sync_pending_payments(now, age)
    outcome = None if ids and payment == "skipped" else payment
    while ids:
        batch = await sync_purchase_batch(ids, now)
        if outcome != "auth" and batch:
            outcome = batch
        async with async_db_session() as db:
            ids = await due_purchase_orders(db, now, age=age)
    return outcome


async def sync_purchase_batch(ids, now, *, shipment=False):
    outcome = None
    synced = []
    for order_id in ids:
        try:
            async with async_db_session() as db, db.begin():
                if shipment:
                    await sync_purchases_for_order(db, order_id, now, shipment=True)
                else:
                    await sync_purchases_for_order(db, order_id, now)
            synced.append(order_id)
        except Exception as exc:
            if outcome != "auth":
                outcome = "auth" if "授权失效" in str(getattr(exc, "msg", "")) else "failed"
            logger.warning("关联采购同步失败，类型 {}", type(exc).__name__)
            # 失败记录仍可复查，避免反复占据本批名额而饿死其他订单。
            if not shipment:
                async with async_db_session() as db, db.begin():
                    order = await db.get(FicOrderModel, order_id, with_for_update=True)
                    if order and (order.purchase_checked_at is None or order.purchase_checked_at < now):
                        order.purchase_checked_at = now
    if shipment:
        return outcome
    for order_id in synced:
        try:
            await purchase_returns.process(order_id, now)  # 只处理本轮已完整同步的交易。
        except Exception as exc:
            outcome = outcome or "failed"
            logger.warning("采购售后回查待核实，类型 {}", type(exc).__name__)
    if synced and getenv("ORDER_DROPSHIP_CANCEL_ENABLED") == "1":
        async with async_db_session() as db:
            keys = await cancellation_candidates(db, synced)
        for key in keys:
            try:
                await cancel_one(key)
            except Exception as exc:
                logger.warning("未付款代发取消待核对，类型 {}", type(exc).__name__)
    return outcome


async def prepare_orders(batch=()):
    # 旧任务无批次参数时不做写入。
    root = category_root()
    if not batch or not preparation_enabled() or root is None:
        return
    redis = Redis.from_url(settings.REDIS_URI)
    try:
        async with async_db_session() as db:
            sids = await candidates(db, batch)
        for sid in sids:
            try:
                async with async_db_session() as db, db.begin():
                    await prepare_order(db, redis, sid, root)
            except Exception as exc:
                logger.warning("代发建档与匹配失败，类型 {}", type(exc).__name__)
                async with async_db_session() as db, db.begin():
                    row = await db.get(SourceOrderModel, sid, with_for_update=True)
                    if row and (row.state == "pending" or retry_preparation(row)):
                        row.state, row.reason = "paused", "快麦建档或匹配结果未知，请核对后再处理"
                        row.validation, row.checked_at, row.notification = None, None, None
    finally:
        await redis.aclose()


async def preflight_orders():
    async with async_db_session() as db:
        sids = await preflight_candidates(db, utcnow())
    await prepare_orders(sids)
    for sid in sids:
        try:
            async with asyncio.timeout(120), async_db_session() as db, db.begin():
                ready = await preflight_one(db, sid, utcnow())
            if ready:
                async with async_db_session() as db, db.begin():
                    reserved = await native_draft.prepare(db, sid)
                if reserved:
                    attempt_id, body = reserved
                    if body is None:
                        await dispatch_orders(sid)
                        continue
                    try:
                        code = await native_draft.send_once(body)
                    except Exception as exc:
                        summary = exc.diagnostic if isinstance(exc, native_draft.kuaimai_cli.CliFailure) else {
                            "stage": "unexpected_error", "type": type(exc).__name__,
                        }
                        if summary["stage"] == "domain_unconfigured":
                            logger.warning("草稿请求未发出，attempt_id={} path={} error={}",
                                           attempt_id, native_draft.CREATE_PATH, summary)
                            async with async_db_session() as db, db.begin():
                                await native_draft.record_not_sent(db, sid, attempt_id, summary)
                            continue
                        logger.warning("草稿创建响应不明，立即回查，attempt_id={} path={} error={}",
                                       attempt_id, native_draft.CREATE_PATH, summary)
                        await reconcile_draft(sid, attempt_id)
                    else:
                        await reconcile_draft(sid, attempt_id, code, acknowledged=True)
                    await dispatch_orders(sid)
        except Exception as exc:
            logger.warning("整单采购预检暂未完成，类型 {}", type(exc).__name__)


async def reconcile_draft(sid, attempt_id, code=None, *, acknowledged=False):
    try:
        async with asyncio.timeout(120), async_db_session() as db, db.begin():
            await native_draft.confirm(db, sid, attempt_id, code, acknowledged=acknowledged)
    except Exception as exc:
        logger.warning("草稿关联待人工确认，类型 {}", type(exc).__name__)
        async with async_db_session() as db, db.begin():
            await native_draft.uncertain(db, sid, attempt_id)


async def review_segment(db, redis, task, now):
    config = await OrderService(db).config()
    if config.payment_start is None or config.payment_start > now:
        return False
    local_midnight = now.replace(tzinfo=UTC).astimezone(CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
    target = local_midnight.astimezone(UTC).replace(tzinfo=None)
    progress = await checkpoint(db, task)
    if progress.review_target is None or (
        progress.completed_through == progress.review_target and progress.review_target < target
    ):
        progress.review_target = target
        progress.completed_through = target - timedelta(days=30)
    start = progress.completed_through
    if start >= progress.review_target:
        return False
    end = min(start + timedelta(hours=6), progress.review_target)
    window = start, end
    if task == "refund_review":
        await sync_refunds(db, config.payment_start, now, review=window)
    else:
        result = await OrderService(db).sync(redis, review=window)
        if result.get("skipped"):
            return False
    progress.completed_through = end
    return end < progress.review_target


async def _review(task):
    redis = Redis.from_url(settings.REDIS_URI)
    try:
        now = utcnow()
        for _ in range(120):
            async with async_db_session() as db, db.begin():
                if not await review_segment(db, redis, task, now):
                    return
    finally:
        await redis.aclose()


@watch("销售每日复核")
async def review_orders():
    await _review("order_review")


@watch("退款每日复核")
async def review_refunds():
    await _review("refund_review")


async def notify_orders():
    from uuid import uuid4

    redis = Redis.from_url(settings.REDIS_URI)
    token = uuid4().hex
    locked = False
    route_token = None
    try:
        locked = bool(await redis.set("order:notice:lock", token, nx=True, ex=360))
        if not locked:
            return
        async with asyncio.timeout(300):
            await flush_alerts(redis)
            async with async_db_session() as db:
                route_token = current_route.set(routing(await db.get(OrderConfigModel, 1)))
            try:
                async with async_db_session() as db, db.begin():
                    await notify_unpaid(db, redis, utcnow())
            except Exception as exc:
                logger.warning("代发付款提醒发送失败，类型 {}", type(exc).__name__)
            try:
                async with async_db_session() as db, db.begin():
                    await notify_cancel_review(db, redis, utcnow())
            except Exception as exc:
                logger.warning("代发采购取消提醒发送失败，类型 {}", type(exc).__name__)
            try:
                async with async_db_session() as db, db.begin():
                    await notify_aftersales(db, redis)
            except Exception as exc:
                logger.warning("代发售后提醒发送失败，类型 {}", type(exc).__name__)
            try:
                async with async_db_session() as db, db.begin():
                    await notify_mapping_changes(db, redis)
            except Exception as exc:
                logger.warning("映射变化提醒发送失败，类型 {}", type(exc).__name__)
            try:
                async with async_db_session() as db, db.begin():
                    await notify_mobile_conflicts(db, redis)
            except Exception as exc:
                logger.warning("收件号码冲突通知失败，类型 {}", type(exc).__name__)
            async with async_db_session() as db:
                ids = await pending_ids(db)
            try:
                async with async_db_session() as db, db.begin():
                    await self_audit.notify_audits(db, redis)
            except Exception as exc:
                logger.warning("自发审单提醒发送失败，类型 {}", type(exc).__name__)
            for sid in ids:
                async with async_db_session() as db, db.begin():
                    await notify_one(db, redis, sid)
    finally:
        if route_token is not None:
            current_route.reset(route_token)
        if locked:
            await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, "order:notice:lock", token)
        await redis.aclose()
