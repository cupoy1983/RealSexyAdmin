from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Path, Request
from fastapi.routing import APIRoute
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import db_getter, redis_getter
from app.core.router_class import OperationLogRoute
from app.plugin.module_selection.research.assistance import AssistanceService
from app.plugin.module_selection.research.assistance_notification import queue_batch_issues
from app.plugin.module_selection.research.assistance_schema import DesktopExchange
from app.plugin.module_selection.research.desktop import exchange_http
from app.plugin.module_selection.research.plan import FEATURE
from app.plugin.module_selection.research.schema import ClaimSchema, LeaseSchema, ResultSubmitSchema
from app.plugin.module_selection.research.service import ResearchService

from .auth import machine_auth
from .reliability import deliver, first_failure, record_alive
from .rotation_evidence import record_claim, record_result

CollectorRouter = APIRouter(prefix="/collector", tags=["选品采集执行端"], route_class=OperationLogRoute)
Machine = Annotated[AuthSchema, Depends(machine_auth)]
DB = Annotated[AsyncSession, Depends(db_getter)]
Cache = Annotated[Redis, Depends(redis_getter)]
TaskID = Annotated[int, Path(ge=1)]
RunID = Annotated[int, Path(ge=1)]


@CollectorRouter.get("/capabilities", summary="采集端协议与来源能力")
async def capabilities(auth: Machine, redis: Cache):
    await record_alive(redis)
    return SuccessResponse(data={"protocol_versions": [1, 2], "sources": ["amazon"], "markets": ["amazon:US"], "features": [FEATURE, "product_watch_v1", "assistance_desktop_v1"], "lease_seconds": 300, "assistance_version": 1, "reliability_version": 1, "retry_reason_codes": True})


@CollectorRouter.post("/claim", summary="机器凭据领取研究任务")
async def claim(request: Request, auth: Machine, db: DB, redis: Cache, data: Annotated[ClaimSchema | None, Body()] = None):
    job = await ResearchService(auth, db).claim(data)
    if job is not None:
        await record_claim(request, job["run_id"])
    await record_alive(redis)
    return SuccessResponse(data=job)


@CollectorRouter.post("/{task_id}/runs/{run_id}/heartbeat", summary="机器凭据延长批次租约")
async def heartbeat(auth: Machine, db: DB, task_id: TaskID, run_id: RunID, data: Annotated[LeaseSchema, Body()], redis: Cache, background: BackgroundTasks):
    await ResearchService(auth, db).heartbeat(task_id, run_id, data.token)
    await record_alive(redis)
    if data.retry_notice:
        member = await first_failure(redis, task_id, run_id, data.retry_notice)
        background.add_task(deliver, redis, member)
    command = await AssistanceService(auth, db, redis).publish(task_id, run_id, data.secret) if data.secret else None
    return SuccessResponse(data={"secret": command})


async def desktop_exchange(auth: Machine, redis: Cache, task_id: TaskID, run_id: RunID, window: str, data: DesktopExchange):
    return SuccessResponse(data={"secret": await exchange_http(redis, task_id, run_id, window, data.secret)})


CollectorRouter.add_api_route(
    "/{task_id}/runs/{run_id}/assistance/desktop/{window}", desktop_exchange,
    methods=["POST"], summary="传输本批次的实时接管数据", route_class_override=APIRoute,
)


@CollectorRouter.post("/{task_id}/runs/{run_id}/result", summary="机器凭据回传采集结果")
async def result(
    request: Request, auth: Machine, db: Annotated[AsyncSession, Depends(db_getter, scope="function")],
    task_id: TaskID, run_id: RunID, data: Annotated[ResultSubmitSchema, Body()],
    background: BackgroundTasks, redis: Annotated[Redis, Depends(redis_getter)],
):
    outcome = await ResearchService(auth, db).submit(task_id, run_id, data.token, data.result)
    # Acknowledge only after the result is committed and its notices are queued.
    # A Redis failure leaves the result replayable from the worker's spool.
    await db.commit()
    for member in await queue_batch_issues(redis, task_id, run_id, data.result):
        background.add_task(deliver, redis, member)
    if outcome["status"] == "completed":
        await record_result(request, run_id)
    return SuccessResponse(data=outcome)
