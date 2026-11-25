"""平台采集会话接口：挂在 /product 容器下，由 core/discover.py 自动注册。

本仓只做同源代理与权限，1688 登录态与浏览器都在 collector（ADR-0046 决策 14）。
"""

from typing import Annotated

from fastapi import APIRouter, Body, Path, Query, Security
from fastapi.responses import JSONResponse

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission
from app.core.router_class import OperationLogRoute

from . import service
from .schema import SessionCheckSchema, SessionScopeSchema

SessionRouter = APIRouter(route_class=OperationLogRoute, prefix="/capture/session", tags=["平台采集会话"])
Auth = Annotated[AuthSchema, Security(AuthPermission(["module_product:capture:session"]))]


def _scope(collector_id: str, platform: str, account: str) -> SessionScopeSchema:
    return SessionScopeSchema(collector_id=collector_id, platform=platform, account=account)


@SessionRouter.get("/capabilities", summary="在线执行端与平台", response_model=ResponseSchema[dict])
async def capabilities_controller(auth: Auth) -> JSONResponse:
    return SuccessResponse(data=await service.capabilities(), msg="查询采集执行端成功")


@SessionRouter.get("", summary="会话状态（只读缓存，不启动浏览器）", response_model=ResponseSchema[dict])
async def status_controller(
    auth: Auth,
    collector_id: Annotated[str, Query(min_length=1, description="执行端标识")],
    platform: Annotated[str, Query(min_length=1, description="平台")],
    account: Annotated[str, Query(min_length=1, description="账号别名")],
) -> JSONResponse:
    result = await service.status(_scope(collector_id, platform, account))
    return SuccessResponse(data=result, msg="查询平台采集会话状态成功")


@SessionRouter.post("/check", summary="请求实际检查会话", response_model=ResponseSchema[dict])
async def check_controller(auth: Auth, data: Annotated[SessionCheckSchema, Body()]) -> JSONResponse:
    result = await service.check(
        _scope(data.collector_id, data.platform, data.account), force=data.force
    )
    return SuccessResponse(data=result, msg="会话检查已提交")


@SessionRouter.post("/access", summary="申请登录或处理验证入口", response_model=ResponseSchema[dict])
async def access_controller(auth: Auth, data: Annotated[SessionScopeSchema, Body()]) -> JSONResponse:
    result = await service.access(_scope(data.collector_id, data.platform, data.account))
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
