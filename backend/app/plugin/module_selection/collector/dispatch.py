"""Armbian-owned batch scheduling and durable result ingestion."""

import asyncio
import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import time

import httpx
from redis.asyncio import Redis
from sqlalchemy import select

from app.config.setting import settings
from app.core.base_model import MappedBase
from app.core.database import async_db_session
from app.core.logger import logger
from app.plugin.module_selection.category.crud import CategoryCRUD
from app.plugin.module_selection.collection.dispatch_store import encode
from app.plugin.module_selection.collection.schema import CollectionResult
from app.plugin.module_selection.research.assistance_notification import queue_batch_issues, reminder_text
from app.plugin.module_selection.research.model import ResearchRunModel, ResearchTaskModel
from app.plugin.module_selection.research.plan import BUSINESS_ZONE, FEATURE
from app.plugin.module_selection.research.products import WATCH_FEATURE
from app.plugin.module_selection.research.schema import ClaimSchema
from app.plugin.module_selection.research.service import LEASE_SECONDS, ResearchService, conflict, utcnow
from app.utils.import_util import ImportUtil

from .auth import collector_identity
from .dispatch_client import BatchDispatchClient
from .reliability import enqueue, first_failure, record_alive


IN_FLIGHT = ("pending", "active", "resuming", "receipt")
CAPABILITIES = ClaimSchema(protocol_version=2, sources=["amazon"], markets=["amazon:US"],
                           features=[FEATURE, WATCH_FEATURE])


@dataclass(frozen=True)
class Dispatch:
    run_id: int
    task_id: int
    state: str
    generation: int | None
    request: dict
    cancelled: bool = False


def reference(run, task):
    return Dispatch(run.id, task.id, run.dispatch_state, run.dispatch_generation, task.request,
                    run.status == "cancelled" or task.active_run_id != run.id)


class Dispatcher:
    def __init__(self, user_id, client, redis, session_factory=async_db_session):
        self.user_id, self.client, self.redis, self.session_factory = user_id, client, redis, session_factory

    async def reserve(self):
        async with self.session_factory() as db, db.begin():
            await CategoryCRUD(db).lock()
            auth = await collector_identity(db, self.user_id)
            run, task = ResearchRunModel, ResearchTaskModel
            tasks = select(run, task).join(task, task.id == run.task_id).order_by(run.id).limit(1)
            active = (await db.execute(tasks.where(run.dispatch_state.in_(IN_FLIGHT)))).first()
            if active:
                if active[0].created_id != self.user_id:
                    raise conflict("已有其他账号的派单批次，请先核对执行身份")
                return reference(*active)
            cancelled = (await db.execute(tasks.where(run.dispatch_state == "deferred", run.status == "cancelled"))).first()
            if cancelled:
                return reference(*cancelled)
            legacy = await db.scalar(select(run.id).where(run.status == "running", run.dispatch_state.is_(None),
                                                          run.lease_until >= utcnow()).limit(1))
            if legacy is not None:
                return None
            due = (await db.execute(tasks.where(run.dispatch_state == "deferred", run.status == "running",
                                                run.lease_until <= utcnow()))).first()
            if due:
                # A ready deferred batch gets its next retry only after at least one slot
                # was available for other work during its cooldown.
                due[0].dispatch_state = "resuming"
                return reference(*due)
            job = await ResearchService(auth, db).claim(CAPABILITIES, dispatched=True)
            if job:
                return Dispatch(job["run_id"], job["task_id"], "pending", None, job["request"])
        return None

    async def mark(self, dispatch, state, *, generation=None, delay=LEASE_SECONDS):
        async with self.session_factory() as db, db.begin():
            await CategoryCRUD(db).lock()
            run = await db.get(ResearchRunModel, dispatch.run_id)
            if run is None or run.dispatch_state != dispatch.state:
                return
            run.dispatch_state = state
            run.lease_until = utcnow() + timedelta(seconds=delay)
            if generation is not None:
                run.dispatch_generation = generation

    async def ingest(self, dispatch, payload):
        raw = payload["result"]
        digest = hashlib.sha256(encode(raw).encode()).hexdigest()
        if digest != payload["result_hash"]:
            raise conflict("Collector 的批次结果摘要不匹配")
        result = CollectionResult.model_validate(raw)
        if result.status != "completed":
            raise conflict("Collector 批次尚未完整完成，结果继续留存")
        async with self.session_factory() as db, db.begin():
            await CategoryCRUD(db).lock()
            auth = await collector_identity(db, self.user_id)
            service = ResearchService(auth, db)
            run = await db.get(ResearchRunModel, dispatch.run_id)
            task = await service.task(dispatch.task_id)
            if run is None or run.created_id != self.user_id or run.dispatch_state not in IN_FLIGHT:
                raise conflict("批次派单已变更，结果留在 Collector")
            await service._save_result(task, run, result)
            run.dispatch_state = "receipt"
        await queue_batch_issues(self.redis, dispatch.task_id, dispatch.run_id, result)
        await self.client.acknowledge(dispatch.run_id, digest)
        await self.mark(Dispatch(dispatch.run_id, dispatch.task_id, "receipt", None, dispatch.request), "finished")

    async def step(self):
        capabilities = await self.client.capabilities()
        if capabilities.get("protocol_version") != 1:
            raise RuntimeError("Collector 尚未支持独立派单协议")
        await record_alive(self.redis)
        dispatch = await self.reserve()
        if dispatch is None:
            return
        run_id = dispatch.run_id
        if dispatch.cancelled and dispatch.state != "receipt":
            try:
                await self.client.cancel(run_id)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
            await self.mark(dispatch, "finished")
            return
        if dispatch.state == "pending":
            data = await self.client.submit(run_id, dispatch.task_id, dispatch.request)
        elif dispatch.state == "resuming":
            data = await self.client.retry(run_id, dispatch.generation)
        else:
            data = await self.client.status(run_id)
        state = data["state"]
        progress = data.get("progress") or {}
        if progress.get("retry_reason"):
            await first_failure(self.redis, dispatch.task_id, run_id, progress["retry_reason"])
        if state == "complete":
            await self.ingest(dispatch, await self.client.read_result(run_id))
        elif state == "acknowledged" and dispatch.state == "receipt":
            await self.mark(dispatch, "finished")
        elif state == "retry_waiting":
            await enqueue(self.redis, f"batch:{dispatch.task_id}:{run_id}:deferred:{data['generation']}",
                          f"选品批次等待补跑｜任务 {dispatch.task_id}，批次 {run_id}。"
                          f"原因 {progress.get('retry_reason') or 'collection_failed'}，"
                          f"诊断编号 {progress.get('diagnostic_ref') or '未留档'}。已有结果暂存，其他批次可继续。")
            await self.mark(dispatch, "deferred", generation=data["generation"], delay=max(0, data["ready_at"] - time()))
        elif state in {"queued", "running", "waiting_human", "waiting_reopen", "reopening", "reopening_active", "cooldown"}:
            if state in {"waiting_human", "waiting_reopen"}:
                episode = progress.get("verification_episode") or 1
                notice = f"batch:{dispatch.task_id}:{run_id}:verification:dispatch"
                message = reminder_text(dispatch.task_id, run_id, None)
                await enqueue(self.redis, f"{notice}:{episode}", message)
                now = datetime.fromtimestamp(time(), BUSINESS_ZONE)
                if now.hour in (12, 18) and now.minute < 5:
                    slot = now.strftime("%Y%m%d:%H")
                    await enqueue(self.redis, f"{notice}:reminder:{slot}", message)
            await self.mark(dispatch, "active")
        else:
            raise conflict("Collector 的批次状态与后台不一致，请核对后继续")


async def main():
    user_id = int(os.environ["SELECTION_DISPATCH_USER_ID"])
    ImportUtil.find_models(MappedBase)
    async with (
        BatchDispatchClient.from_file(os.environ["SELECTION_DISPATCH_CREDENTIALS_FILE"]) as client,
        Redis.from_url(settings.REDIS_URI, decode_responses=True) as redis,
    ):
        dispatcher = Dispatcher(user_id, client, redis)
        while True:
            lock = redis.lock("selection:dispatcher", timeout=120, blocking=False)
            try:
                if await lock.acquire():
                    try:
                        async with asyncio.timeout(90):
                            await dispatcher.step()
                    finally:
                        await lock.release()
            except Exception as error:
                logger.warning(f"选品派单暂未完成，将重试。{type(error).__name__}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
