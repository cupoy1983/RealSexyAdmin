from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Security
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.response import SuccessResponse
from app.core.base_schema import AuthSchema
from app.core.dependencies import AuthPermission, db_getter
from app.core.router_class import OperationLogRoute

from .schema import CategoryCreateSchema, CategoryFields, CategoryImportApplySchema, CategoryImportSchema
from .service import CategoryService

CategoryRouter = APIRouter(prefix="/category", tags=["选品类目"], route_class=OperationLogRoute)
Auth = Annotated[AuthSchema, Security(AuthPermission(["module_selection:research:access"]))]
DB = Annotated[AsyncSession, Depends(db_getter)]
CategoryID = Annotated[int, Path(ge=1)]


@CategoryRouter.get("/tree", summary="查询团队共享类目树")
async def tree(auth: Auth, db: DB):
    return SuccessResponse(data=await CategoryService(auth, db).tree())


@CategoryRouter.post("/create", summary="建立类目")
async def create(auth: Auth, db: DB, data: Annotated[CategoryCreateSchema, Body()]):
    return SuccessResponse(data=await CategoryService(auth, db).save(data))


@CategoryRouter.put("/update/{category_id}", summary="修改类目名称层级及状态")
async def update(auth: Auth, db: DB, category_id: CategoryID, data: Annotated[CategoryFields, Body()]):
    return SuccessResponse(data=await CategoryService(auth, db).save(data, category_id))


@CategoryRouter.delete("/delete/{category_id}", summary="删除未被引用的叶类目")
async def delete(auth: Auth, db: DB, category_id: CategoryID):
    await CategoryService(auth, db).delete(category_id)
    return SuccessResponse()


@CategoryRouter.get("/template", summary="下载类目 CSV 模板")
async def template(auth: Auth):
    import csv
    import io
    import json

    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(["code", "name", "parent_code", "sort_order", "status", "search_keywords", "source", "external_id"])
    writer.writerow(["example_root", "示例大类", "", 0, 0, "[]", "manual", ""])
    writer.writerow(["example_child", "示例子类", "example_root", 0, 0,
                     json.dumps(["sample keyword", "another keyword"]), "manual", ""])
    text = output.getvalue()
    return Response(text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="selection-categories.csv"'})


@CategoryRouter.post("/import/preview", summary="预览类目 CSV 导入")
async def preview(auth: Auth, db: DB, data: Annotated[CategoryImportSchema, Body()]):
    return SuccessResponse(data=await CategoryService(auth, db).preview(data.csv_text))


@CategoryRouter.post("/import/apply", summary="原子应用已预览的类目导入")
async def apply_import(auth: Auth, db: DB, data: Annotated[CategoryImportApplySchema, Body()]):
    return SuccessResponse(data=await CategoryService(auth, db).apply_import(data.csv_text, data.preview_hash))
