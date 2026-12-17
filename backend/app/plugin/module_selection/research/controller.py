from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Path, Query, Security, WebSocket
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema, PaginationQueryParam
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.router_class import OperationLogRoute
from app.modules.system.auth.service import LoginService

from .assistance import AssistanceService
from .assistance_notification import notify_batch_issues
from .assistance_schema import AssistanceCommand
from .desktop import Peer, relay
from .maintenance import MaintenanceService
from .plan import FEATURE, PlanService
from .products import ProductService
from .schema import (
    ClaimSchema,
    CollectionPlanSchema,
    CollectorRefreshSchema,
    LeaseSchema,
    MaintenancePolicySchema,
    MaintenanceProductSchema,
    ProductQuerySchema,
    ResearchCreateSchema,
    ResearchQuerySchema,
    ResultSubmitSchema,
    WatchSaveSchema,
)
from .service import ResearchService

ResearchRouter = APIRouter(prefix="/research-task", tags=["选品研究任务"], route_class=OperationLogRoute)
Auth = Annotated[AuthSchema, Security(AuthPermission(["module_selection:research:access"]))]
DB = Annotated[AsyncSession, Depends(db_getter)]
TaskID = Annotated[int, Path(ge=1)]
RunID = Annotated[int, Path(ge=1)]


@ResearchRouter.get("/capabilities", summary="查询研究任务协议及已启用采集来源")
async def capabilities(auth: Auth):
    return SuccessResponse(data={"protocol_versions": [1, 2], "sources": ["amazon"], "markets": ["amazon:US"], "features": [FEATURE, "product_watch_v1"], "lease_seconds": 300, "assistance_version": 1})


@ResearchRouter.get("/plan", summary="每日采集计划与当日去重进度")
async def plan_detail(auth: Auth, db: DB):
    return SuccessResponse(data=await PlanService(auth, db).progress())


@ResearchRouter.put("/plan", summary="保存人工选定的自动采集类目及目标")
async def plan_save(auth: Auth, db: DB, data: Annotated[CollectionPlanSchema, Body()]):
    return SuccessResponse(data=await PlanService(auth, db).save(data))


@ResearchRouter.post("/token/refresh", summary="刷新专用采集会话，沿用系统会话校验及轮换")
async def refresh_collector_token(db: DB, redis: Annotated[Redis, Depends(redis_getter)], data: CollectorRefreshSchema):
    # 访问令牌可能已过期；刷新令牌由既有认证服务验证。字段名保持日志脱敏。
    return SuccessResponse(data=await LoginService.refresh_token(db=db, redis=redis, refresh_token=data.refresh_token))


@ResearchRouter.post("/create", summary="创建类目研究任务")
async def create(auth: Auth, db: DB, data: Annotated[ResearchCreateSchema, Body()]):
    return SuccessResponse(data=await ResearchService(auth, db).create(data))


@ResearchRouter.get("/list", summary="分页查询共享研究任务")
async def page(auth: Auth, db: DB, pagination: Annotated[PaginationQueryParam, Depends()],
               search: Annotated[ResearchQuerySchema, Query()]):
    return SuccessResponse(data=await ResearchService(auth, db).crud.page(pagination.page_no, pagination.page_size, search))


@ResearchRouter.get("/detail/{task_id}", summary="研究任务及历次观测")
async def detail(auth: Auth, db: DB, task_id: TaskID):
    return SuccessResponse(data=await ResearchService(auth, db).detail(task_id))


@ResearchRouter.post("/claim", summary="独立执行端领取一个任务")
async def claim(auth: Auth, db: DB, data: Annotated[ClaimSchema | None, Body()] = None):
    return SuccessResponse(data=await ResearchService(auth, db).claim(data))


@ResearchRouter.post("/{task_id}/runs/{run_id}/heartbeat", summary="延长执行租约")
async def heartbeat(auth: Auth, db: DB, task_id: TaskID, run_id: RunID, data: Annotated[LeaseSchema, Body()], redis: Annotated[Redis, Depends(redis_getter)]):
    await ResearchService(auth, db).heartbeat(task_id, run_id, data.token)
    command = await AssistanceService(auth, db, redis).publish(task_id, run_id, data.secret) if data.secret else None
    return SuccessResponse(data={"secret": command})


@ResearchRouter.get("/{task_id}/runs/{run_id}/assistance", summary="查看当前采集页的临时人工接管画面")
async def assistance_view(auth: Auth, db: DB, task_id: TaskID, run_id: RunID, redis: Annotated[Redis, Depends(redis_getter)]):
    return SuccessResponse(data={"secret": await AssistanceService(auth, db, redis).view(task_id, run_id)})


@ResearchRouter.post("/{task_id}/runs/{run_id}/assistance", summary="人工操作当前采集验证页")
async def assistance_command(auth: Auth, db: DB, task_id: TaskID, run_id: RunID, data: AssistanceCommand, redis: Annotated[Redis, Depends(redis_getter)]):
    result = await AssistanceService(auth, db, redis).command(task_id, run_id, data)
    if data.action == "resume":
        return SuccessResponse(data=result, msg="复核请求已提交")
    return SuccessResponse(data=result)


@ResearchRouter.get("/{task_id}/runs/{run_id}/assistance/diagnostic", summary="查看选品导航超时的诊断现场")
async def assistance_diagnostic(auth: Auth, db: DB, task_id: TaskID, run_id: RunID, redis: Annotated[Redis, Depends(redis_getter)]):
    response = SuccessResponse(data={"secret": await AssistanceService(auth, db, redis).diagnostic(task_id, run_id)})
    response.headers["Cache-Control"] = "no-store"
    return response


@ResearchRouter.post("/{task_id}/runs/{run_id}/assistance/desktop", summary="打开本批次的实时接管窗口")
async def assistance_desktop(auth: Auth, db: DB, task_id: TaskID, run_id: RunID, redis: Annotated[Redis, Depends(redis_getter)]):
    result = await AssistanceService(auth, db, redis).desktop(task_id, run_id)
    return SuccessResponse(data={"secret": result})


@ResearchRouter.websocket("/{task_id}/runs/{run_id}/assistance/desktop/{window}/{peer}")
async def assistance_socket(socket: WebSocket, task_id: int, run_id: int, window: str, peer: Peer):
    await relay(socket, task_id, run_id, window, peer)


@ResearchRouter.post("/{task_id}/runs/{run_id}/result", summary="回传不可覆盖的观测批次")
async def submit(
    auth: Auth, db: Annotated[AsyncSession, Depends(db_getter, scope="function")], task_id: TaskID, run_id: RunID,
    data: Annotated[ResultSubmitSchema, Body()], background: BackgroundTasks, redis: Annotated[Redis, Depends(redis_getter)],
):
    outcome = await ResearchService(auth, db).submit(task_id, run_id, data.token, data.result)
    if not outcome["replayed"]:
        background.add_task(notify_batch_issues, redis, task_id, run_id, data.result)
    return SuccessResponse(data=outcome)


@ResearchRouter.post("/retry/{task_id}", summary="人工重新排队并保留历史批次")
async def retry(auth: Auth, db: DB, task_id: TaskID):
    return SuccessResponse(data=await ResearchService(auth, db).transition(task_id, "retry"))


@ResearchRouter.post("/cancel/{task_id}", summary="取消等待或执行中的任务")
async def cancel(auth: Auth, db: DB, task_id: TaskID):
    return SuccessResponse(data=await ResearchService(auth, db).transition(task_id, "cancel"))




@ResearchRouter.get("/products", summary="按最新观测筛选商品")
async def products(auth: Auth, db: DB, search: Annotated[ProductQuerySchema, Depends()],
                   page_no: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    return SuccessResponse(data=await ProductService(auth, db).page(search, page_no, page_size))


@ResearchRouter.get("/products/{asin}/history", summary="同一配送地区的商品观测历史")
async def product_history(auth: Auth, db: DB, asin: Annotated[str, Path(pattern=r"^[A-Z0-9]{10}$")],
                          postal_code: Annotated[str, Query(pattern=r"^\d{5}$")] = "10001",
                          page_no: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    return SuccessResponse(data=await ProductService(auth, db).history(asin, postal_code, page_no, page_size))


@ResearchRouter.get("/watches", summary="团队竞品跟踪清单")
async def watches(auth: Auth, db: DB):
    return SuccessResponse(data=await ProductService(auth, db).watches())


@ResearchRouter.put("/watches", summary="保存竞品跟踪与周期")
async def watch_save(auth: Auth, db: DB, data: WatchSaveSchema):
    return SuccessResponse(data=await ProductService(auth, db).save_watch(data))


@ResearchRouter.get("/maintenance", summary="商品库分层维护配置与状态")
async def maintenance_detail(auth: Auth, db: DB):
    return SuccessResponse(data=await MaintenanceService(auth, db).detail())


@ResearchRouter.put("/maintenance", summary="仅在人工选定类目中保存商品库维护安排")
async def maintenance_save(auth: Auth, db: DB, data: MaintenancePolicySchema):
    return SuccessResponse(data=await MaintenanceService(auth, db).save(data))


@ResearchRouter.put("/maintenance/product", summary="人工设置商品维护级别或恢复补采")
async def maintenance_product(auth: Auth, db: DB, data: MaintenanceProductSchema):
    return SuccessResponse(data=await MaintenanceService(auth, db).assign(data))
