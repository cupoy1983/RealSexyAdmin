"""商品档案 CRUD：仅封装单表读写；同步重建与写回编排在 service 层。"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_crud import CRUDBase
from app.core.base_schema import AuthSchema

from .model import ItemModel, SellerCatModel, SyncBatchModel


class SellerCatCRUD(CRUDBase[SellerCatModel, dict[str, Any], dict[str, Any]]):
    """商品分类树"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=SellerCatModel, auth=auth, db=db)


class ItemCRUD(CRUDBase[ItemModel, dict[str, Any], dict[str, Any]]):
    """供商品档案、采集与刊登读取共享商品目录。"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=ItemModel, auth=auth, db=db)

    async def _build_conditions(self, include_deleted: bool = False, **kwargs):
        # 档案由快麦同步，创建人不是商品的可见范围。保留软删除和业务筛选。
        conditions = [] if include_deleted else [ItemModel.is_deleted.is_(False)]
        for field, value in kwargs.items():
            if value is None or value == "":
                continue
            column = getattr(ItemModel, field)
            if isinstance(value, tuple):
                conditions.extend(self._resolve_condition(column, value))
            else:
                conditions.append(column == value)
        return conditions


class SyncBatchCRUD(CRUDBase[SyncBatchModel, dict[str, Any], dict[str, Any]]):
    """同步批次"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=SyncBatchModel, auth=auth, db=db)
