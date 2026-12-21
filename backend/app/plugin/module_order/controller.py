from typing import Annotated

from fastapi import APIRouter, Depends, Query, Security
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.exceptions import CustomException
from app.core.router_class import OperationLogRoute

from .jobs import POLL_CADENCE_KEY, POLL_INTERVAL_KEY, order_lifespan
from .notification import notice_settings, routing
from .platform_query import Channel, ChannelError, inspect_order
from .recovery import OrderRecovery
from .schema import AuditSettings, ConfigUpdateSchema, PollingUpdate
from .service import OrderService, purchase_window

OrderRouter = APIRouter(route_class=OperationLogRoute, tags=["订单中心"], lifespan=order_lifespan)


@OrderRouter.get("/platform-query/{channel}/{sid}", summary="核验平台订单收件字段")
async def query_platform_order(channel: Channel, sid: str, auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:sync"]))]):
    try:
        result = await inspect_order(channel, sid)
    except ChannelError as exc:
        raise CustomException(msg=str(exc)) from None
    return SuccessResponse(data=result)


@OrderRouter.get("/config", summary="订单中心运行配置")
async def get_config(auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:query"]))], db: Annotated[AsyncSession, Depends(db_getter)]):
    row = await OrderService(db).config()
    start, end = purchase_window(row)
    return SuccessResponse(data={
        "auto_purchase_enabled": row.auto_purchase_enabled, "payment_start": row.payment_start,
        "purchase_window_start": start.strftime("%H:%M"), "purchase_window_end": end.strftime("%H:%M"),
        "cli_expires_at": row.cli_expires_at, "supplier_message": row.supplier_message,
        "synced_at": row.synced_at, "last_count": row.last_count,
        "business_configured": bool(routing(row).business), "system_configured": bool(routing(row).system),
        "overdue_minutes": routing(row).overdue, "notification_enabled": notice_settings().ORDER_DINGTALK_NOTIFY_ENABLED,
        "stream_enabled": notice_settings().ORDER_DINGTALK_STREAM_ENABLED,
        "health": (row.sync_health or {}).get("tasks", {}),
        "pending_alerts": len((row.sync_health or {}).get("pending", [])),
    })


@OrderRouter.put("/config", summary="保存代发设置")
async def save_config(data: ConfigUpdateSchema, auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:config"]))], db: Annotated[AsyncSession, Depends(db_getter)]):
    await OrderService(db).save_config(data)
    return SuccessResponse(msg="订单中心配置已保存")


@OrderRouter.get("/polling", summary="读取订单轮询间隔")
async def get_polling(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:query"]))],
    redis: Annotated[Redis, Depends(redis_getter)],
):
    seconds = await redis.get(POLL_INTERVAL_KEY)
    return SuccessResponse(data={"seconds": int(seconds) if seconds else None})


@OrderRouter.put("/polling", summary="保存订单轮询间隔")
async def save_polling(
    data: PollingUpdate,
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:config"]))],
    redis: Annotated[Redis, Depends(redis_getter)],
):
    if data.seconds is None:
        await redis.delete(POLL_INTERVAL_KEY, POLL_CADENCE_KEY)
    else:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(POLL_INTERVAL_KEY, data.seconds)
            pipe.delete(POLL_CADENCE_KEY)
            await pipe.execute()
    return SuccessResponse(msg="轮询间隔已保存")


@OrderRouter.get("/list", summary="来源订单与待处理原因")
async def list_orders(auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:query"]))], db: Annotated[AsyncSession, Depends(db_getter)], page_no: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    return SuccessResponse(data=await OrderService(db).page(page_no, page_size))


@OrderRouter.post("/sync", summary="立即同步来源订单（不下单）")
async def sync_orders(auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:sync"]))], db: Annotated[AsyncSession, Depends(db_getter)], redis: Annotated[Redis, Depends(redis_getter)]):
    return SuccessResponse(data=await OrderService(db).sync(redis, manual=True), msg="订单同步完成")


@OrderRouter.post("/retry/{sid}", summary="请求重新处理（不立即下单）")
async def retry_order(sid: str, auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:sync"]))], db: Annotated[AsyncSession, Depends(db_getter)]):
    return SuccessResponse(data=await OrderRecovery(db).retry(sid, auth.user.id), msg="已恢复待处理，等待下一轮重新核对；尚未下单")


@OrderRouter.get("/history/{sid}", summary="采购尝试与人工操作记录")
async def order_history(sid: str, auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:query"]))], db: Annotated[AsyncSession, Depends(db_getter)]):
    return SuccessResponse(data=await OrderRecovery(db).history(sid))


@OrderRouter.get("/audit-settings", summary="读取自营店铺自动审单规则")
async def get_audit_settings(auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:config"]))],
                             db: Annotated[AsyncSession, Depends(db_getter)]):
    config = await OrderService(db).config()
    return SuccessResponse(data={"settings": AuditSettings.model_validate(config.audit_config or {}).model_dump()})


@OrderRouter.put("/audit-settings", summary="保存自营店铺自动审单规则")
async def save_audit_settings(data: AuditSettings, auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:config"]))],
                              db: Annotated[AsyncSession, Depends(db_getter)]):
    from .self_audit import save_settings

    await save_settings(db, data)
    return SuccessResponse(msg="自动审单设置已保存")


@OrderRouter.get("/audit-templates", summary="读取销售仓库可用的电子面单名称")
async def get_audit_templates(auth: Annotated[AuthSchema, Security(AuthPermission(["module_order:config"]))],
                              db: Annotated[AsyncSession, Depends(db_getter)]):
    from .self_audit import template_options

    return SuccessResponse(data=await template_options(db))
