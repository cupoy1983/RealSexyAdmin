"""商品档案接口：路由挂在 /product 容器下，由 core/discover.py 自动注册。"""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Security, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ErrorResponse, ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema, PageResultSchema, PaginationQueryParam
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.router_class import OperationLogRoute

from .schema import (
    ItemCreateSchema,
    ItemOutSchema,
    ItemQueryParam,
    ItemUpdateSchema,
    ManualSyncSchema,
    SellerCatNodeSchema,
    SellerCatPrefixSchema,
    SyncResultSchema,
)
from .service import ProductArchiveService

ArchiveRouter = APIRouter(route_class=OperationLogRoute, prefix="/archive", tags=["商品档案"])


@ArchiveRouter.get("/remote-root-cats", summary="快麦实时一级根类目（同步下拉用）", response_model=ResponseSchema[list[dict]])
async def get_remote_root_cats_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).remote_root_cats()
    return SuccessResponse(data=result, msg="查询快麦根类目成功")


@ArchiveRouter.get("/root-cats", summary="已同步的一级根类目", response_model=ResponseSchema[list[dict]])
async def get_root_cats_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).root_cats()
    return SuccessResponse(data=result, msg="查询根类目成功")


@ArchiveRouter.get("/cat-tree", summary="商品分类树（点击展开子类目）", response_model=ResponseSchema[list[SellerCatNodeSchema]])
async def get_cat_tree_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).cat_tree()
    return SuccessResponse(data=result, msg="查询商品分类树成功")


@ArchiveRouter.get("/sync-status", summary="最近一次成功同步时间（编辑前提醒）", response_model=ResponseSchema[dict])
async def get_sync_status_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).sync_status()
    return SuccessResponse(data=result, msg="查询同步状态成功")


@ArchiveRouter.get("/list", summary="分页查询商品档案", response_model=ResponseSchema[PageResultSchema[ItemOutSchema]])
async def get_item_list_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:query"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    page: Annotated[PaginationQueryParam, Depends()],
    search: Annotated[ItemQueryParam, Query()],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).page(
        page_no=page.page_no, page_size=page.page_size, search=search, order_by=page.order_by,
    )
    return SuccessResponse(data=result, msg="查询商品档案成功")


@ArchiveRouter.get("/detail/{id}", summary="商品档案详情（含规格）", response_model=ResponseSchema[ItemOutSchema])
async def get_item_detail_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:detail"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    id: Annotated[int, Path(description="商品本地ID", ge=1)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).detail(id=id)
    return SuccessResponse(data=result, msg="查询商品详情成功")


@ArchiveRouter.post("/manual-sync", summary="手动同步选中根类目的商品与分类", response_model=ResponseSchema[SyncResultSchema])
async def manual_sync_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:sync"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    data: Annotated[ManualSyncSchema, Body(description="同步参数")],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).sync(root_cid=data.root_cid)
    return SuccessResponse(data=result, msg="同步完成")


@ArchiveRouter.put("/update/{id}", summary="编辑商品并写回快麦")
async def update_item_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    id: Annotated[int, Path(description="商品本地ID", ge=1)],
    data: Annotated[ItemUpdateSchema, Body(description="编辑参数")],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).update(id=id, data=data)
    if result.success:
        return SuccessResponse(msg=result.msg)
    return ErrorResponse(msg=result.msg)


@ArchiveRouter.delete("/delete/{id}", summary="停用商品并写回快麦（按钮文案：删除）")
async def deactivate_item_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:delete"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    id: Annotated[int, Path(description="商品本地ID", ge=1)],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).deactivate(id=id)
    if result.success:
        return SuccessResponse(msg=result.msg)
    return ErrorResponse(msg=result.msg)


@ArchiveRouter.put("/cat-prefix", summary="设置末级类目商家编码前缀", response_model=ResponseSchema[dict])
async def set_cat_prefix_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    data: Annotated[SellerCatPrefixSchema, Body(description="末级类目cid与前缀")],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).set_cat_prefix(
        cid=data.cid, code_prefix=data.code_prefix
    )
    return SuccessResponse(data=result, msg="编码前缀已保存")


@ArchiveRouter.post("/create", status_code=status.HTTP_201_CREATED, summary="新增商品并写回快麦", response_model=ResponseSchema[dict])
async def create_item_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:create"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    redis: Annotated[Redis, Depends(redis_getter)],
    data: Annotated[ItemCreateSchema, Body(description="新增参数")],
) -> JSONResponse:
    result = await ProductArchiveService(auth, db, redis).create(data=data)
    return SuccessResponse(data=result, msg=f"新增商品成功，商家编码 {result['outer_id']}")
