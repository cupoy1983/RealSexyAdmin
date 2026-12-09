from typing import Annotated

from fastapi import APIRouter, Depends, Query, Security
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter

from .revenue import monthly_allocation, monthly_cost_matrix
from .service import approval_profit_month

ProfitRouter = APIRouter(prefix="/profit", tags=["电商店铺利润"])


@ProfitRouter.get("/approval-month", summary="查询月度钉钉审批科目")
async def approval_profit_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:profit:view"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
):
    return SuccessResponse(data=await approval_profit_month(db, month))


class AllocationConfirmation(BaseModel):
    month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    confirmed: bool


@ProfitRouter.get("/revenue-allocation", summary="预览月度收入及待分摊费用")
async def preview_revenue_allocation(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:profit:view"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
):
    report = await monthly_allocation(db, month)
    report["cost_matrix"] = await monthly_cost_matrix(db, report)
    return SuccessResponse(data=report)


@ProfitRouter.post("/revenue-allocation", summary="确认收入齐备并计算费用分摊")
async def confirm_revenue_allocation(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:profit:view"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    payload: AllocationConfirmation,
):
    report = await monthly_allocation(db, payload.month, payload.confirmed)
    report["cost_matrix"] = await monthly_cost_matrix(db, report)
    return SuccessResponse(data=report)
