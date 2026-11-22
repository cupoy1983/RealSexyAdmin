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
    """商品主档"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=ItemModel, auth=auth, db=db)


class SyncBatchCRUD(CRUDBase[SyncBatchModel, dict[str, Any], dict[str, Any]]):
    """同步批次"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=SyncBatchModel, auth=auth, db=db)
