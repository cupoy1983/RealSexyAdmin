from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Security
from redis.asyncio import Redis
from redis.exceptions import LockError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.database import async_db_session
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.exceptions import CustomException
from app.plugin.infra.integration.dingtalk_client import DingtalkClient

from ..profit.service import APPLICATION, PURCHASE, RECEIPT, approval_amounts, money, normalize
from .model import ApprovalModel
from .service import LEGACY_PURCHASE_TEMPLATE, approval_fields, in_approval_scope, sync_approvals

ApprovalRouter = APIRouter(prefix="/approval", tags=["电商钉钉审批"])


@ApprovalRouter.post("/sync", summary="同步钉钉审批台账")
async def sync_approval_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:approval:sync"]))],
    redis: Annotated[Redis, Depends(redis_getter)],
    start: date,
    end: date,
):
    try:
        async with redis.lock("ecommerce:dingtalk:approval:sync", timeout=3600, blocking=False):
            async with async_db_session() as db, db.begin():
                result = await sync_approvals(db, DingtalkClient(redis), start, end)
    except LockError as exc:
        raise CustomException(msg="钉钉审批同步锁不可用，请稍后重试") from exc
    return SuccessResponse(data=result, msg="钉钉审批同步完成")



def approval_total(row: ApprovalModel) -> str | None:
    fields = {field.get("name") or "": field.get("value") for field in row.form}
    try:
        amounts = approval_amounts(row.template_name, fields)
        return str(sum((amount for _, amount in amounts), Decimal("0.00"))) if amounts else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None

@ApprovalRouter.get("/list", summary="查询本地钉钉审批台账")
async def list_approval_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_ecommerce:approval:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    template_name: str | None = None,
    approved: bool | None = None,
    month: Annotated[str | None, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
):
    filters = []
    if template_name in {PURCHASE, LEGACY_PURCHASE_TEMPLATE}:
        filters.append(ApprovalModel.template_name.in_((PURCHASE, LEGACY_PURCHASE_TEMPLATE)))
    elif template_name:
        filters.append(ApprovalModel.template_name == template_name)
    if approved is not None:
        filters.append(ApprovalModel.accounting_month.is_not(None) if approved else ApprovalModel.accounting_month.is_(None))
    if month:
        filters.append(ApprovalModel.accounting_month == month)
    rows = (await db.scalars(
        select(ApprovalModel).where(*filters)
        .order_by(ApprovalModel.finished_at.desc(), ApprovalModel.instance_id)
    )).all()
    scoped = [(row, approval_fields(row.form)) for row in rows]
    scoped = [(row, fields) for row, fields in scoped if in_approval_scope(row.template_name, fields)]
    items = [item for row, fields in scoped for item in approval_list_items(row, fields)]
    start = (page - 1) * page_size
    return SuccessResponse(data={
        "total": len(items),
        "items": items[start:start + page_size],
    })


def approval_list_item(row: ApprovalModel, fields: dict) -> dict:
    template = PURCHASE if row.template_name == LEGACY_PURCHASE_TEMPLATE else row.template_name
    if template == RECEIPT:
        store = fields.get("成人类目")
        category = fields.get("收款原因")
    elif row.template_name == APPLICATION:
        platform = normalize(str(fields.get("平台选择") or ""))
        store = next((value for label, value in fields.items()
                      if label.endswith("店铺") and normalize(label[:-2]) == platform), None)
        category = fields.get("支出费用类型")
    else:
        store = None
        category = fields.get("采购类型" if template == PURCHASE else "用款种类")
    remark = next(
        (value for key in ("备注", "说明")
         if isinstance(value := fields.get(key), str) and value.strip().lower() not in {"", "null"}),
        None,
    )
    return {
        "row_key": f"{row.instance_id}:approval",
        "instance_id": row.instance_id,
        "approval_number": fields.get("审批编号"),
        "template_name": template,
        "amount": approval_total(row),
        "store_name": store,
        "category": category,
        "finished_at": row.finished_at.isoformat(sep=" ", timespec="seconds") if row.finished_at else None,
        "remark": remark,
    }


def approval_list_items(row: ApprovalModel, fields: dict) -> list[dict]:
    item = approval_list_item(row, fields)
    if row.template_name != APPLICATION or fields.get("支出费用类型") != "推广费用（销量权重）":
        return [item]
    try:
        amounts = approval_amounts(row.template_name, fields)
        principals = [amount for account, amount in amounts if account == "principal_pending_reconciliation"]
        if not principals:
            return [item]
        principal = sum(principals, Decimal("0.00"))
        raw_total = fields.get("总金额")
        total = money(raw_total) if raw_total not in (None, "", "null") else sum(
            (amount for _, amount in amounts), Decimal("0.00"),
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return [item]
    activity = {**item, "row_key": f"{row.instance_id}:activity", "activity": True, "amount": str(principal)}
    remainder = total - principal
    if remainder == 0:
        return [activity]
    item["amount"] = str(remainder)
    return [activity, item]
