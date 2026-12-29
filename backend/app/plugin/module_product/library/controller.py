from typing import Annotated

from fastapi import APIRouter, Depends, Query, Security
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.router_class import OperationLogRoute
from app.plugin.module_product.archive.service import ProductArchiveService
from app.plugin.module_product.capture.pool_service import categories

from . import category_review, service
from .service import ProductEdit, ProductTransfer

LibraryRouter = APIRouter(route_class=OperationLogRoute, prefix="/library", tags=["产品库"])
Database = Annotated[AsyncSession, Depends(db_getter)]
ReadAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:library:query"]))]
TransferAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:library:transfer"]))]
ArchiveCreateAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:create"]))]
EditAuth = Annotated[AuthSchema, Security(AuthPermission(["module_product:library:update"]))]
Cache = Annotated[Redis, Depends(redis_getter)]


@LibraryRouter.get("/categories")
async def category_options(auth: ReadAuth, db: Database):
    return SuccessResponse(data=await categories(db, include_path=True))


@LibraryRouter.get("/products")
async def products(
    auth: ReadAuth, db: Database,
    keyword: Annotated[str, Query(max_length=256)] = "",
    category_id: Annotated[int | None, Query(ge=1)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    abnormal_only: bool = False,
):
    return SuccessResponse(data=await service.list_products(
        db, keyword=keyword.strip(), category_id=category_id, page=page, page_size=page_size, abnormal_only=abnormal_only,
    ))


@LibraryRouter.get("/products/{identifier}")
async def product_detail(auth: ReadAuth, db: Database, identifier: int):
    return SuccessResponse(data=await service.detail(db, identifier))


@LibraryRouter.put("/products/{identifier}")
async def edit(
    auth: EditAuth,
    db: Database, identifier: int, data: ProductEdit,
):
    product = await service.edit_product(db, identifier, data)
    return SuccessResponse(data=product, msg="产品资料已保存")


@LibraryRouter.post("/products/{identifier}/category-review")
async def review_product_category(auth: EditAuth, redis: Cache, identifier: int):
    return SuccessResponse(data=await category_review.review_product(identifier, redis))


@LibraryRouter.post("/products/{identifier}/category-review/confirm")
async def confirm_product_category(auth: EditAuth, db: Database, identifier: int):
    await category_review.confirm_current(db, identifier)
    return SuccessResponse(msg="已确认原类目正确")


@LibraryRouter.post("/category-review/backfill")
async def backfill_category_exceptions(
    auth: EditAuth, db: Database, after: Annotated[int, Query(ge=0, le=2147483647)] = 0,
):
    return SuccessResponse(data=await category_review.backfill_history(db, after))


@LibraryRouter.delete("/products/{identifier}")
async def delete(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:library:delete"]))],
    db: Database, identifier: int,
):
    await service.delete_product(db, identifier)
    return SuccessResponse(msg="已从产品库删除")


@LibraryRouter.get("/transfer/categories")
async def transfer_categories(auth: TransferAuth, archive_auth: ArchiveCreateAuth, db: Database, redis: Cache):
    return SuccessResponse(data=await ProductArchiveService(archive_auth, db, redis).cat_tree())


@LibraryRouter.post("/products/{identifier}/transfer")
async def transfer(
    auth: TransferAuth, archive_auth: ArchiveCreateAuth, db: Database, redis: Cache,
    identifier: int, selection: ProductTransfer,
):
    row = await service.get_product(db, identifier)
    data = service.transfer_data(row, selection)
    return SuccessResponse(data=await ProductArchiveService(archive_auth, db, redis).create(data))


@LibraryRouter.post("/products/{identifier}/sync-codes")
async def sync_product_codes(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    db: Database, redis: Cache, identifier: int,
):
    from .code_sync import sync_codes
    return SuccessResponse(data=await sync_codes(db, identifier, redis))
