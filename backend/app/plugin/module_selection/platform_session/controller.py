from typing import Annotated

from fastapi import APIRouter, Depends, Request, Security
from redis.asyncio import Redis

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, redis_getter
from app.core.router_class import OperationLogRoute

from ..collector.auth import machine_auth
from .schema import CheckRequest, OperationID, PollRequest, SessionObservation, SessionResult, SessionScope
from .service import PlatformSessionService

SessionRouter = APIRouter(prefix="/platform-session", tags=["共享平台采集会话"], route_class=OperationLogRoute)
SessionWorkerRouter = APIRouter(prefix="/platform-session-worker", tags=["平台会话执行端"], route_class=OperationLogRoute)
Auth = Annotated[AuthSchema, Security(AuthPermission(["module_selection:research:access"]))]
Machine = Annotated[AuthSchema, Depends(machine_auth)]
Cache = Annotated[Redis, Depends(redis_getter)]


@SessionRouter.get("/capabilities")
async def capabilities(auth: Auth, redis: Cache):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).call("capabilities"))


@SessionRouter.get("")
async def status(auth: Auth, redis: Cache, scope: Annotated[SessionScope, Depends()]):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).status(scope))


@SessionRouter.post("/check")
async def check(auth: Auth, redis: Cache, data: CheckRequest):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).request(data, "check", force=data.force))


@SessionRouter.post("/access")
async def access(auth: Auth, redis: Cache, data: SessionScope):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).request(data, "access"))


@SessionRouter.get("/operation/{operation_id}")
async def operation(auth: Auth, redis: Cache, operation_id: OperationID):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).operation(operation_id))


@SessionRouter.post("/operation/{operation_id}/entry")
async def entry(auth: Auth, redis: Cache, operation_id: OperationID):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).operation(operation_id, claim_entry=True))


@SessionWorkerRouter.post("/poll")
async def poll(request: Request, auth: Machine, redis: Cache, data: PollRequest):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).call("poll", request.state.collector_id, data.platforms))


@SessionWorkerRouter.post("/result")
async def result(request: Request, auth: Machine, redis: Cache, data: SessionResult):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).call("complete", request.state.collector_id,
        data.operation_id, data.secret, data.state, data.reason, data.token))


@SessionWorkerRouter.post("/observation")
async def observation(request: Request, auth: Machine, redis: Cache, data: SessionObservation):
    return SuccessResponse(data=await PlatformSessionService(auth, redis).call("observe", request.state.collector_id,
        data.platform, data.account, data.generation, data.state, data.reason, data.observed_at))


@SessionWorkerRouter.get("/state")
async def worker_state(request: Request, auth: Machine, redis: Cache, scope: Annotated[SessionScope, Depends()]):
    if scope.collector_id != request.state.collector_id:
        from app.core.exceptions import CustomException
        raise CustomException(msg="不能查询其他执行端的会话", status_code=403)
    return SuccessResponse(data=await PlatformSessionService(auth, redis).status(scope))
