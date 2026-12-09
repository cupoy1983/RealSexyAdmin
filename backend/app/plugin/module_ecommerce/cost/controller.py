from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Security, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema, PageResultSchema, PaginationQueryParam
from app.core.dependencies import AuthPermission, db_getter
from app.core.router_class import OperationLogRoute

from .schema import (
    CostAllocationOutSchema,
    CostAllocationQueryParam,
    CostDetailCreateSchema,
    CostDetailOutSchema,
    CostDetailQueryParam,
    CostDetailUpdateSchema,
)
from .service import CostDetailService

CostRouter = APIRouter(route_class=OperationLogRoute, prefix="/cost", tags=["电商成本录入"])


@CostRouter.get("/detail/{id}", summary="获取成本明细详情", response_model=ResponseSchema[CostDetailOutSchema])
async def get_cost_detail_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:detail"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    id: Annotated[int, Path(description="成本明细ID", ge=1)],
) -> JSONResponse:
    result = await CostDetailService(auth, db).detail(id=id)
    return SuccessResponse(data=result, msg="获取成本明细详情成功")


@CostRouter.get("/list", summary="分页查询成本明细", response_model=ResponseSchema[PageResultSchema[CostDetailOutSchema]])
async def get_cost_list_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    page: Annotated[PaginationQueryParam, Depends()],
    search: Annotated[CostDetailQueryParam, Query()],
) -> JSONResponse:
    result = await CostDetailService(auth, db).page(
        page_no=page.page_no, page_size=page.page_size, search=search, order_by=page.order_by,
    )
    return SuccessResponse(data=result, msg="查询成本明细列表成功")


@CostRouter.get("/allocation/list", summary="分页查询分摊结果", response_model=ResponseSchema[PageResultSchema[CostAllocationOutSchema]])
async def get_cost_allocation_list_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    page: Annotated[PaginationQueryParam, Depends()],
    search: Annotated[CostAllocationQueryParam, Query()],
) -> JSONResponse:
    result = await CostDetailService(auth, db).allocation_page(
        page_no=page.page_no, page_size=page.page_size, search=search, order_by=page.order_by,
    )
    return SuccessResponse(data=result, msg="查询分摊结果成功")


@CostRouter.post("/create", status_code=status.HTTP_201_CREATED, summary="录入成本（自动分期+分摊）", response_model=ResponseSchema[CostDetailOutSchema])
async def create_cost_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:create"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    data: Annotated[CostDetailCreateSchema, Body(description="录入参数")],
) -> JSONResponse:
    result = await CostDetailService(auth, db).create(data=data)
    return SuccessResponse(data=result, msg="录入成本成功")


@CostRouter.put("/update/{id}", summary="修改成本（整组重建+重摊）", response_model=ResponseSchema[CostDetailOutSchema])
async def update_cost_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:update"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    id: Annotated[int, Path(description="成本明细ID", ge=1)],
    data: Annotated[CostDetailUpdateSchema, Body(description="修改参数")],
) -> JSONResponse:
    result = await CostDetailService(auth, db).update(id=id, data=data)
    return SuccessResponse(data=result, msg="修改成本成功")


@CostRouter.delete("/delete", summary="删除成本（整组删+重摊）", response_model=ResponseSchema[None])
async def delete_cost_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:delete"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    ids: Annotated[list[int], Body(description="成本明细ID列表")],
) -> JSONResponse:
    await CostDetailService(auth, db).delete(ids=ids)
    return SuccessResponse(msg="删除成本成功")


@CostRouter.post("/allocate/{month}", summary="手工重摊某月（幂等）", response_model=ResponseSchema[None])
async def allocate_cost_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:cost:allocate"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    month: Annotated[str, Path(description="归属月 YYYY-MM")],
) -> JSONResponse:
    await CostDetailService(auth, db).allocate(month=month)
    return SuccessResponse(msg="重摊本月成功")