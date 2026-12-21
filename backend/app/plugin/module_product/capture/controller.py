"""平台采集会话接口：挂在 /product 容器下，由 core/discover.py 自动注册。

传输层走 infra 的 `CollectorClient`，本文件只做权限与参数校验（ADR-0046 决策 14）。
1688 登录态与浏览器都在 collector，本仓不保存。
"""

import asyncio
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path, Query, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter
from app.core.exceptions import CustomException
from app.core.router_class import OperationLogRoute

from app.plugin.infra.crawler.product_jobs.capture_batches import BatchSettings, BatchSubmit, canonical_shop

from . import batch_candidates, batch_review, pool_service, service
from .schema import CurrentProductSchema, JobSubmitSchema, SessionCheckSchema, SessionScopeSchema

@asynccontextmanager
async def batch_lifespan(app):
    worker = asyncio.create_task(batch_review.serve_batch_processing(app,capture_batch_call))
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


SessionRouter = APIRouter(route_class=OperationLogRoute, prefix="/capture/session", tags=["平台采集会话"], lifespan=batch_lifespan)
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


class BatchLinksInput(BaseModel):
    links: str = Field(max_length=1_000_000)


@SessionRouter.post("/batch/preview", response_model=ResponseSchema[dict])
async def batch_preview_controller(auth: Auth, db: Database, data: BatchLinksInput):
    urls, invalid, duplicates = batch_candidates.parse_links(data.links)
    eligible = await batch_candidates.exclude_archived(db, urls)
    states = {}
    for start in range(0,len(eligible),500):
        states.update(await capture_batch_call("inspect",{"links":eligible[start:start+500]}))
    eligible = [url for url in eligible if states.get(url) in {"new","reuse"}]
    return SuccessResponse(data={
        "urls": eligible, "invalid_lines": invalid, "duplicates": duplicates,
        "excluded": len(urls) - len(eligible), "states": states,
    })


class BatchEnqueueInput(BaseModel):
    links: list[str] = Field(min_length=1, max_length=5000)
    session_name: str = Field(pattern=r"^[a-zA-Z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}$")
    request_id: UUID
    source: Literal["links", "shop"] = "links"


class ShopDiscoveryInput(BaseModel):
    url: str = Field(max_length=2048)
    session_name: str = Field(pattern=r"^[a-zA-Z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}$")
    request_id: UUID


@SessionRouter.post("/batch/discover", response_model=ResponseSchema[dict])
async def batch_discover_controller(auth: Auth, data: ShopDiscoveryInput):
    try:
        canonical_shop(data.url)
    except ValueError as exc:
        raise CustomException(msg="请输入 1688 店铺首页 HTTPS 链接") from exc
    return SuccessResponse(data=await capture_batch_call("discover", data.model_dump(mode="json")))


@SessionRouter.get("/batch/discover/{job_id}", response_model=ResponseSchema[dict])
async def batch_discovery_status_controller(auth: Auth, job_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]):
    return SuccessResponse(data=await capture_batch_call("discovery-status",{"job_id":job_id}))


class BatchControlInput(BaseModel):
    action: Literal["enable", "disable", "pause", "resume", "cancel", "retry", "delete"]
    batch_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    item_id: int | None = Field(default=None, gt=0)


class BatchItemsInput(BaseModel):
    batch_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    page: int = Field(default=1, ge=1, le=100000)
    size: int = Field(default=20, ge=1, le=100)


async def capture_batch_call(action, data=None):
    method = "POST" if data is not None else "GET"
    kwargs = {"json": data} if data is not None else {}
    return await service._run("1688 批量采集", lambda client: client.request(method, f"capture-batch/{action}", **kwargs))


@SessionRouter.get("/batch", response_model=ResponseSchema[dict])
async def batch_overview_controller(auth: Auth):
    return SuccessResponse(data=await capture_batch_call("overview"))


@SessionRouter.post("/batch", response_model=ResponseSchema[dict])
async def batch_enqueue_controller(auth: Auth, db: Database, data: BatchEnqueueInput):
    links = list(dict.fromkeys(service.canonical_offer_url(url) for url in data.links))
    eligible = await batch_candidates.exclude_archived(db, links)
    if not eligible:
        return SuccessResponse(data={"batches": [], "skipped": len(links), "replayed": False})
    request = BatchSubmit(**data.model_dump(exclude={"links"}), links=eligible, actor_id=auth.user.id)
    result = await capture_batch_call("submit", request.model_dump(mode="json"))
    result["skipped"] += len(links) - len(eligible)
    return SuccessResponse(data=result)


@SessionRouter.post("/batch/settings", response_model=ResponseSchema[dict])
async def batch_settings_controller(auth: Auth, data: BatchSettings):
    return SuccessResponse(data=await capture_batch_call("settings", data.model_dump()))


@SessionRouter.post("/batch/control", response_model=ResponseSchema[dict])
async def batch_control_controller(auth: Auth, data: BatchControlInput):
    return SuccessResponse(data=await capture_batch_call("control", data.model_dump()))


@SessionRouter.post("/batch/items", response_model=ResponseSchema[dict])
async def batch_items_controller(auth: Auth, data: BatchItemsInput):
    return SuccessResponse(data=await capture_batch_call("items", data.model_dump()))


class ReviewQuery(BaseModel):
    state: Literal["ready", "ignored", "stored", "importing"] = "ready"
    batch_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    keyword: str = Field(default="", max_length=100)
    page: int = Field(default=1, ge=1, le=100000)
    size: int = Field(default=20, ge=1, le=500)


class ReviewSkuEdit(BaseModel):
    name: EditedName | None = None
    weight: float | None = Field(default=None, ge=0, le=100000, allow_inf_nan=False)
    price: float | None = Field(default=None, gt=0, le=100000000, allow_inf_nan=False)
    excluded: bool = False


class ReviewPatch(BaseModel):
    title: EditedName | None = None
    category_code: str | None = Field(default=None, max_length=64)
    sku_edits: dict[str, ReviewSkuEdit] | None = Field(default=None, max_length=1000)


class ReviewSelection(BaseModel):
    id: int = Field(gt=0)
    version: int = Field(ge=0)


class ReviewEdit(BaseModel):
    items: list[ReviewSelection] = Field(min_length=1, max_length=500)
    patch: ReviewPatch | None = None
    action: Literal["ignore", "restore", "classify"] | None = None


@SessionRouter.post("/batch/reviews", response_model=ResponseSchema[dict])
async def batch_reviews_controller(auth: Auth, data: ReviewQuery):
    return SuccessResponse(data=await capture_batch_call("reviews", data.model_dump()))


@SessionRouter.get("/batch/review/{item_id}", response_model=ResponseSchema[dict])
async def batch_review_controller(auth: Auth, item_id: int):
    return SuccessResponse(data=await capture_batch_call("review", {"id": item_id}))


@SessionRouter.post("/batch/review/edit", response_model=ResponseSchema[dict])
async def batch_review_edit_controller(auth: Auth, db: Database, data: ReviewEdit):
    options = await pool_service.categories(db)
    catalog = {option["code"]: option["name"] for option in options}
    patch = data.patch.model_dump(exclude_unset=True) if data.patch else {}
    if patch.get("category_code") and patch["category_code"] not in catalog:
        raise CustomException(msg="请选择已启用的末级采集类目")
    failed = []
    succeeded = 0
    skipped = 0
    for item in data.items:
        try:
            changes = patch
            action = data.action
            if action == "classify":
                from .batch_review import classify
                row = await capture_batch_call("review", {"id": item.id})
                if row["patch"].get("category_code"):
                    skipped += 1
                    continue
                key = await classify(row, catalog)
                if not key:
                    failed.append({"id": item.id, "reason": "模型未识别到合适的末级类目"})
                    continue
                changes = {"category_code": key}
                action = None
            await capture_batch_call("edit", {
                **item.model_dump(), "actor_id": auth.user.id, "patch": changes, "action": action,
            })
            succeeded += 1
        except CustomException as exc:
            failed.append({"id": item.id, "reason": exc.msg})
    return SuccessResponse(data={"succeeded": succeeded, "skipped": skipped, "failed": failed})


class BatchPreflightInput(BaseModel):
    items: list[ReviewSelection] = Field(min_length=1, max_length=500)


class CheckedReview(ReviewSelection):
    source_job_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class BatchImportInput(BaseModel):
    items: list[CheckedReview] = Field(min_length=1, max_length=500)
    import_id: UUID


@SessionRouter.post("/batch/import/preflight", response_model=ResponseSchema[dict])
async def batch_import_preflight_controller(auth: Auth, db: Database, data: BatchPreflightInput):
    catalog = {option["code"] for option in await pool_service.categories(db)}
    ready, failed = [], []
    for item in data.items:
        row = {}
        try:
            row = await capture_batch_call("review", {"id": item.id})
            if row["version"] != item.version:
                raise CustomException(msg="商品修改已变化，请刷新后重新选择")
            batch_review.prepare(row,catalog)
            ready.append({**item.model_dump(),"source_job_id":row["source_job_id"]})
        except CustomException as exc:
            failed.append({"id":item.id,"url":row.get("url"),"reason":exc.msg})
    return SuccessResponse(data={"ready":ready,"failed":failed})


@SessionRouter.post("/batch/import", response_model=ResponseSchema[dict])
async def batch_import_controller(auth: Auth, data: BatchImportInput):
    await capture_batch_call("import",{**data.model_dump(mode="json"),"actor_id":auth.user.id})
    return SuccessResponse(data={"import_id":str(data.import_id)})


@SessionRouter.get("/batch/imports", response_model=ResponseSchema[list])
async def batch_imports_controller(auth: Auth):
    return SuccessResponse(data=await capture_batch_call("imports",{}))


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
