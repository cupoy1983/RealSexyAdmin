from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_crud import CRUDBase
from app.core.base_schema import AuthSchema

from .model import CostAllocationModel, CostDetailModel
from .schema import (
    CostAllocationOutSchema,
    CostDetailCreateSchema,
    CostDetailUpdateSchema,
)


class CostDetailCRUD(CRUDBase[CostDetailModel, CostDetailCreateSchema, CostDetailUpdateSchema]):
    """成本明细 CRUD"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=CostDetailModel, auth=auth, db=db)


class CostAllocationCRUD(CRUDBase[CostAllocationModel, CostAllocationOutSchema, CostAllocationOutSchema]):
    """成本分摊结果 CRUD"""

    def __init__(self, auth: AuthSchema, db: AsyncSession) -> None:
        super().__init__(model=CostAllocationModel, auth=auth, db=db)