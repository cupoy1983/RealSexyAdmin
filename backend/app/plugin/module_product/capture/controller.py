"""平台采集会话接口：挂在 /product 容器下，由 core/discover.py 自动注册。

传输层走 infra 的 `CollectorClient`，本文件只做权限与参数校验（ADR-0046 决策 14）。
1688 登录态与浏览器都在 collector，本仓不保存。
"""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter
from app.core.router_class import OperationLogRoute

from . import pool_service, service
from .schema import CurrentProductSchema, JobSubmitSchema, SessionCheckSchema, SessionScopeSchema

SessionRouter = APIRouter(route_class=OperationLogRoute, prefix="/capture/session", tags=["平台采集会话"])
Auth = Annotated[AuthSchema, Security(AuthPermission(["module_product:capture:session"]))]
Database = Annotated[AsyncSession, Depends(db_getter)]


EditedName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class RetainedSku(BaseModel):
    name: EditedName | None = None
    weight: float | None = Field(default=None, ge=0, lt=100_000_000, allow_inf_nan=False)
    source_sku_id: str = Field(default="", max_length=64)
    source_spec_name: str = Field(min_length=1, max_length=500)


class PoolSaveInput(BaseModel):
    title: EditedName | None = None
    url: str = Field(min_length=10, max_length=2048)
    category_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    task_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    retained_skus: list[RetainedSku] | None = Field(default=None, min_length=1, max_length=1000)


@SessionRouter.get("/pool/categories", response_model=ResponseSchema[list])
async def pool_categories_controller(auth: Auth, db: Database):
    return SuccessResponse(data=await pool_service.categories(db))


@SessionRouter.post("/pool/products", response_model=ResponseSchema[dict])
async def pool_save_controller(auth: Auth, db: Database, data: PoolSaveInput):
    return SuccessResponse(data=await pool_service.save_product(auth, db, **data.model_dump(exclude_unset=True)))


def _scope(platform: str, session_name: str) -> SessionScopeSchema:
    return SessionScopeSchema(platform=platform, session_name=session_name)


@SessionRouter.get("/capabilities", summary="采集平台与账号别名", response_model=ResponseSchema[dict])
async def capabilities_controller(auth: Auth) -> JSONResponse:
    return SuccessResponse(data=await service.capabilities(), msg="查询采集能力成功")


@SessionRouter.get("", summary="会话状态（只读缓存，不启动浏览器）", response_model=ResponseSchema[dict])
async def status_controller(
    auth: Auth,
    platform: Annotated[str, Query(min_length=1, description="平台，本期固定 1688")],
    session_name: Annotated[str, Query(min_length=1, description="账号别名")],
) -> JSONResponse:
    result = await service.status(_scope(platform, session_name))
    return SuccessResponse(data=result, msg="查询平台采集会话状态成功")


@SessionRouter.post("/check", summary="请求实际检查会话", response_model=ResponseSchema[dict])
async def check_controller(auth: Auth, data: Annotated[SessionCheckSchema, Body()]) -> JSONResponse:
    result = await service.check(_scope(data.platform, data.session_name), force=data.force)
    return SuccessResponse(data=result, msg="会话检查已提交")


@SessionRouter.post("/access", summary="申请登录或处理验证入口", response_model=ResponseSchema[dict])
async def access_controller(auth: Auth, data: Annotated[SessionScopeSchema, Body()]) -> JSONResponse:
    result = await service.access(_scope(data.platform, data.session_name))
    return SuccessResponse(data=result, msg="登录入口申请已提交")


@SessionRouter.get("/operation/{operation_id}", summary="轮询操作进度", response_model=ResponseSchema[dict])
async def operation_controller(
    auth: Auth,
    operation_id: Annotated[str, Path(min_length=1, description="操作标识")],
) -> JSONResponse:
    return SuccessResponse(data=await service.operation(operation_id), msg="查询操作进度成功")


@SessionRouter.post(
    "/operation/{operation_id}/entry",
    summary="一次性领取受保护的 HTTPS 接管入口",
    response_model=ResponseSchema[dict],
)
async def entry_controller(
    auth: Auth,
    operation_id: Annotated[str, Path(min_length=1, description="操作标识")],
) -> JSONResponse:
    return SuccessResponse(data=await service.entry(operation_id), msg="领取接管入口成功")


@SessionRouter.post("/current-product", summary="查询当前商品结果（普通读取，不创建任务）", response_model=ResponseSchema[dict])
async def current_product_controller(
    auth: Auth,
    data: Annotated[CurrentProductSchema, Body()],
) -> JSONResponse:
    result = await service.current_product(platform=data.platform, url=data.url)
    return SuccessResponse(data=result, msg="查询当前商品结果成功")


@SessionRouter.post("/job", summary="提交 1688 采集任务（单条）", response_model=ResponseSchema[dict])
async def submit_job_controller(auth: Auth, data: Annotated[JobSubmitSchema, Body()]) -> JSONResponse:
    result = await service.submit_job(url=data.url, session_name=data.session_name, refresh=data.refresh)
    return SuccessResponse(data=result, msg="采集任务已提交")


@SessionRouter.post("/job/start", summary="复用已有采集结果或提交任务", response_model=ResponseSchema[dict])
async def start_job_controller(auth: Auth, data: Annotated[JobSubmitSchema, Body()]) -> JSONResponse:
    result = await service.submit_job(
        url=data.url, session_name=data.session_name, refresh=data.refresh, reuse_current=True, request_id=data.request_id,
    )
    return SuccessResponse(data=result, msg="采集请求已受理")


@SessionRouter.get("/job/{job_id}", summary="采集任务状态", response_model=ResponseSchema[dict])
async def job_status_controller(
    auth: Auth,
    job_id: Annotated[str, Path(min_length=1, description="任务标识")],
    include_result: bool = False,
) -> JSONResponse:
    return SuccessResponse(data=await service.job_status(job_id, include_result=include_result), msg="查询采集任务成功")


@SessionRouter.get("/job/{job_id}/result", summary="采集结果", response_model=ResponseSchema[dict])
async def job_result_controller(
    auth: Auth,
    job_id: Annotated[str, Path(min_length=1, description="任务标识")],
) -> JSONResponse:
    return SuccessResponse(data=await service.job_result(job_id), msg="获取采集结果成功")
