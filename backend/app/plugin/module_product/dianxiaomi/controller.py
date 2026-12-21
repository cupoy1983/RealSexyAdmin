from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Security
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio.client import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.router_class import OperationLogRoute

from . import batch_service, category_mapping, listing


# 沿用授权标识，已有管理员和运营配置在入口更名后继续生效。
LoginAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:dianxiaomi:shop_manage"]))]
Database = Annotated[AsyncSession, Depends(db_getter)]
Cache = Annotated[Redis, Depends(redis_getter)]
ClaimAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:dianxiaomi:claim"]))]
ClaimRouter = APIRouter(prefix="/dianxiaomi/workflow", tags=["店小秘工作流"], route_class=OperationLogRoute)
LoginRouter = APIRouter(prefix="/dianxiaomi/workflow/login", tags=["店小秘会话"])


SkuCodes = Annotated[list[Annotated[str, Field(min_length=1, max_length=80)]], Field(min_length=1, max_length=100)]


class SkuSelection(BaseModel):
    id: int = Field(gt=0)
    from_pool: bool = False
    sku_codes: SkuCodes
    power_supply: str | None = Field(default=None, max_length=50)


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=30)
    pool_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=30)
    store_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=10)
    request_key: str = Field(pattern=r"^[a-f0-9-]{36}$")
    sku_selections: list[SkuSelection] | None = Field(default=None, max_length=30)


class SwitchInput(BaseModel):
    enabled: bool = Field(strict=True)


@ClaimRouter.get("/options", response_model=ResponseSchema[dict])
async def options_controller(
    auth: ClaimAuth, db: Database, keyword: Annotated[str, Query(max_length=100)] = "",
    store_ids: Annotated[list[int] | None, Query(max_length=10)] = None,
    page: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    data = await batch_service.pool_options(auth, db, keyword.strip(), store_ids, page, page_size)
    return SuccessResponse(data=data)


@ClaimRouter.post("/jobs", response_model=ResponseSchema[dict])
async def submit_controller(auth: ClaimAuth, db: Database, redis: Cache, data: BatchInput):
    return SuccessResponse(data=await batch_service.submit_batch(
        auth, db, data.source_ids, data.store_ids, data.request_key, data.pool_ids,
        sku_selections=data.sku_selections, redis=redis, background=True,
    ))


@ClaimRouter.get("/shops", response_model=ResponseSchema[dict])
async def shops_controller(auth: ClaimAuth, db: Database):
    shops = await batch_service.shop_options(auth, db)
    return SuccessResponse(data={"shops": shops})


@ClaimRouter.get("/session", response_model=ResponseSchema[dict])
async def session_controller(auth: ClaimAuth):
    return SuccessResponse(data=await batch_service.login_status())


class PrepareListingInput(BaseModel):
    id: int = Field(gt=0)
    from_pool: bool = False
    sku_codes: SkuCodes | None = None


@ClaimRouter.post("/aliexpress/prepare", response_model=ResponseSchema[dict])
async def prepare_listing_controller(auth: ClaimAuth, db: Database, redis: Cache, data: PrepareListingInput):
    return SuccessResponse(data=await listing.prepare(auth, db, data.id, data.from_pool, data.sku_codes, redis=redis))


@ClaimRouter.get("/aliexpress/variants", response_model=ResponseSchema[list])
async def listing_variants_controller(
    auth: ClaimAuth, db: Database, id: Annotated[int, Query(gt=0)], from_pool: bool = False,
):
    _, variants, *_ = await listing.listing_facts(auth, db, id, from_pool)
    return SuccessResponse(data=variants)


@ClaimRouter.get("/queue", response_model=ResponseSchema[dict])
async def queue_controller(auth: ClaimAuth):
    return SuccessResponse(data=await batch_service.queue_overview())


@ClaimRouter.post("/switch", response_model=ResponseSchema[dict])
async def switch_controller(auth: ClaimAuth, data: SwitchInput):
    return SuccessResponse(data=await batch_service.set_switch(data.enabled))


@ClaimRouter.post("/jobs/{job_id}/delete", response_model=ResponseSchema[dict])
async def delete_controller(auth: ClaimAuth, job_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")],
                            selection: dict[str, str]):
    return SuccessResponse(data=await batch_service.delete_job(job_id, selection))


@ClaimRouter.get("/jobs/{job_id}/result", response_model=ResponseSchema[dict])
async def result_controller(auth: ClaimAuth, db: Database, job_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]):
    return SuccessResponse(data=await batch_service.batch_result(db, job_id))


@LoginRouter.post("", response_model=ResponseSchema[dict])
async def login_controller(auth: LoginAuth):
    return SuccessResponse(data=await batch_service.login_access())


@LoginRouter.get("/{operation_id}", response_model=ResponseSchema[dict])
async def login_progress_controller(auth: LoginAuth, operation_id: Annotated[str, Path(min_length=1, max_length=64)]):
    return SuccessResponse(data=await batch_service.login_progress(operation_id))


@LoginRouter.post("/{operation_id}/entry", response_model=ResponseSchema[dict])
async def login_entry_controller(auth: LoginAuth, operation_id: Annotated[str, Path(min_length=1, max_length=64)]):
    return SuccessResponse(data=await batch_service.login_entry(operation_id))


@ClaimRouter.get("/category-mappings", response_model=ResponseSchema[list])
async def list_categories_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:category_mapping:query"]))], db: Database,
    platform: category_mapping.Platform = "aliexpress_full",
):
    return SuccessResponse(data=await category_mapping.read_all(db, platform))


@ClaimRouter.put("/category-mappings", response_model=ResponseSchema[dict])
async def save_categories_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:category_mapping:update"]))], db: Database,
    data: Annotated[list[category_mapping.Rule], Field(min_length=1, max_length=2000)],
):
    await category_mapping.save(db, data)
    return SuccessResponse(data={"count": len(data)})


@ClaimRouter.get("/category-catalog", response_model=ResponseSchema[dict])
async def catalog_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:category_mapping:query"]))], db: Database,
):
    return SuccessResponse(data=await category_mapping.catalog_data(db))


@ClaimRouter.post("/category-catalog/sync", response_model=ResponseSchema[dict])
async def sync_catalog_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:category_mapping:update"]))],
    db: Database, start: bool = False,
):
    result = await batch_service._collector_call("同步速卖通分类", lambda client: client.request(
        "POST" if start else "GET", "dianxiaomi/category-catalog",
    ))
    if result["state"] == "done":
        await category_mapping.apply_catalog(db, result["key"], result.pop("nodes"))
    return SuccessResponse(data=result)
