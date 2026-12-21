"""商品档案接口：路由挂在 /product 容器下，由 core/discover.py 自动注册。"""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, File, Path, Query, Request, Security, UploadFile, status
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import ErrorResponse, ResponseSchema, SuccessResponse
from app.core.base_schema import AuthSchema, PageResultSchema, PaginationQueryParam
from app.core.dependencies import AuthPermission, db_getter, redis_getter
from app.core.exceptions import CustomException
from app.core.router_class import OperationLogRoute
from app.config.path_conf import STATIC_DIR
from app.utils.upload_util import UploadUtil

from .schema import (
    DeliverySaveSchema,
    ItemCreateSchema,
    ItemOutSchema,
    ItemQueryParam,
    ItemUpdateSchema,
    ManualSyncSchema,
    SellerCatNodeSchema,
    SellerCatPrefixSchema,
    SyncResultSchema,
)
from .service import LocalDeliveryService, ProductArchiveService

ArchiveRouter = APIRouter(route_class=OperationLogRoute, prefix="/archive", tags=["商品档案"])


@ArchiveRouter.put("/delivery", summary="保存规格发货方式（仅本地）")
async def save_delivery_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    data: Annotated[DeliverySaveSchema, Body()],
) -> JSONResponse:
    result = await LocalDeliveryService(db).save(data.rows, auth.user.id)
    return SuccessResponse(data=result, msg="本地发货方式已保存")


@ArchiveRouter.post("/delivery-preview", summary="预览发货方式 Excel（不保存）")
async def preview_delivery_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    db: Annotated[AsyncSession, Depends(db_getter)],
    file: Annotated[UploadFile, File()],
) -> JSONResponse:
    from app.core.exceptions import CustomException

    if not (file.filename or "").lower().endswith(".xlsx"):
        raise CustomException(msg="只支持 .xlsx 文件")
    content = await file.read(5 * 1024 * 1024 + 1)
    return SuccessResponse(data=await LocalDeliveryService(db).preview(content), msg="预览完成，尚未保存")


@ArchiveRouter.get("/delivery-template", summary="下载规格发货方式模板")
async def delivery_template_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
) -> Response:
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.append(["规格编码", "发货方式"])
    sheet.column_dimensions["A"].width = 30
    sheet.column_dimensions["B"].width = 18
    validation = DataValidation(type="list", formula1='"未设置,自发,代发"')
    sheet.add_data_validation(validation)
    validation.add("B2:B2001")
    for row in sheet.iter_rows(min_row=2, max_row=2001, max_col=1):
        row[0].number_format = "@"
    output = BytesIO()
    book.save(output)
    book.close()
    return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="sku-delivery.xlsx"'})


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


@ArchiveRouter.post("/sku-image", summary="上传商品规格图", response_model=ResponseSchema[dict])
async def upload_sku_image_controller(
    auth: Annotated[AuthSchema, Security(AuthPermission(["module_product:archive:update"]))],
    request: Request,
    file: Annotated[UploadFile, File()],
) -> JSONResponse:
    extension = (UploadUtil.get_extension_from_filename(file.filename or "") or "").lower()
    if extension.lstrip(".") not in {"jpg", "jpeg", "png", "webp"}:
        raise CustomException(msg="规格图仅支持 JPG、PNG 或 WebP 文件")
    _, path, _ = await UploadUtil.upload_file(
        file=file, base_url=str(request.base_url), upload_type="resource", target_path="product-sku",
    )
    url = request.url_for("static", path=path.resolve().relative_to(STATIC_DIR.resolve()).as_posix())
    return SuccessResponse(data={"url": str(url), "path": url.path}, msg="规格图已上传")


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
    if result.get("mapping_state") in {"exists", "linked", "multiple"}:
        return SuccessResponse(data=result, msg=result["mapping_message"])
    return SuccessResponse(data=result, msg=f"新增商品成功，商家编码 {result['outer_id']}")
