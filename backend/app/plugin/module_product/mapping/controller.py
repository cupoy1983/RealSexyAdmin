"""复用商品档案查询与编辑权限，CLI 凭据始终留在后端。"""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.router_class import OperationLogRoute

from . import mirror
from .procurement import ProcurementCatalog
from .schema import LocalProcurementSchema, PrepareSchema
from .service import MappingService

MappingRouter = APIRouter(prefix="/mapping/1688", tags=["1688 商品映射"], route_class=OperationLogRoute)
QueryAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:mapping:query"]))]
PublishAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:create"]))]
EditAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))]
SyncAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:sync"]))]
Database = Annotated[AsyncSession, Depends(db_getter)]
Cache = Annotated[Redis, Depends(redis_getter)]


@MappingRouter.get("/local-skus", summary="本地采集规格采购映射（不访问快麦）")
async def local_skus(auth: QueryAuth, db: Database, page: Annotated[int, Query(ge=1)] = 1):
    return SuccessResponse(data=await ProcurementCatalog(db).local_rows(page, 10))


@MappingRouter.get("/local-targets", summary="从已有可靠来源中选择 1688 规格")
async def local_targets(auth: QueryAuth, db: Database, offer_id: Annotated[str, Query(pattern=r"^[1-9][0-9]{0,18}$")]):
    return SuccessResponse(data=await ProcurementCatalog(db).targets(offer_id))


@MappingRouter.put("/local-skus", summary="保存采集规格成本、发货方式及采购映射（仅本地）")
async def save_local_sku(auth: EditAuth, db: Database, data: LocalProcurementSchema):
    await ProcurementCatalog(db).save_local(data)
    return SuccessResponse(msg="本地规格采购设置已保存，未写入快麦")


class PreflightSchema(PrepareSchema):
    item_id: int = 1


@MappingRouter.post("/preflight", response_model=ResponseSchema[dict], summary="采集前判重并恢复已有映射关联")
async def preflight_controller(auth: PublishAuth, db: Database, redis: Cache, data: Annotated[PreflightSchema, Body()]) -> JSONResponse:
    from .capture import preflight

    return SuccessResponse(data=await preflight(auth, db, redis, data.source))


@MappingRouter.get("/current/{item_id}", response_model=ResponseSchema[list[dict]], summary="查询商品已有 1688 映射")
async def current_controller(
    auth: QueryAuth,
    db: Database,
    redis: Cache,
    item_id: Annotated[int, Path(gt=0)],
) -> JSONResponse:
    return SuccessResponse(data=await MappingService(db, redis, auth.user.id).current(item_id))


class SyncSchema(BaseModel):
    force: bool = False


class BindSchema(BaseModel):
    record_id: str = Field(pattern=r"^[0-9]{1,64}$")
    sku_code: str = Field(min_length=1, max_length=64)
    replace_confirmed: bool = False
    expected_code: str = Field(default="", max_length=64)


class UnbindSchema(BaseModel):
    record_id: str = Field(pattern=r"^[0-9]{1,64}$")


@MappingRouter.get("/status", response_model=ResponseSchema[dict])
async def status_controller(auth: QueryAuth) -> JSONResponse:
    return SuccessResponse(data=await mirror.status())


@MappingRouter.get("/list", response_model=ResponseSchema[dict])
async def list_controller(
    auth: QueryAuth,
    product_id: str = "",
    keyword: str = "",
    mapped: Annotated[str, Query(pattern="^(|mapped|unmapped)$")] = "",
    page_no: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> JSONResponse:
    return SuccessResponse(data=await mirror.page(product_id, keyword, mapped, page_no, page_size))


@MappingRouter.post("/sync", response_model=ResponseSchema[dict])
async def sync_controller(auth: SyncAuth, redis: Cache, data: SyncSchema) -> JSONResponse:
    return SuccessResponse(data=await mirror.sync(redis, data.force))


@MappingRouter.get("/targets", response_model=ResponseSchema[list[dict]])
async def targets_controller(auth: EditAuth, db: Database, redis: Cache, keyword: str = "") -> JSONResponse:
    await mirror.ensure_ready(redis)
    return SuccessResponse(data=await mirror.target_skus(db, keyword))


@MappingRouter.post("/bind", response_model=ResponseSchema[dict])
async def bind_controller(auth: EditAuth, redis: Cache, data: BindSchema) -> JSONResponse:
    return SuccessResponse(data=await mirror.act(redis, data.record_id, data.sku_code,
        replace_confirmed=data.replace_confirmed, expected_code=data.expected_code))


@MappingRouter.post("/unbind", response_model=ResponseSchema[dict])
async def unbind_controller(auth: EditAuth, redis: Cache, data: UnbindSchema) -> JSONResponse:
    return SuccessResponse(data=await mirror.act(redis, data.record_id, unbind=True))
