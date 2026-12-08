from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .model import CategoryCatalogModel, CategoryModel


class CategoryCRUD:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def lock(self):
        """惰性建立单例记录，兼容全新库 create_all 后直接使用。"""
        dialect = self.db.get_bind().dialect.name
        table = CategoryCatalogModel.__table__
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert
            statement = insert(table).values(id=1, revision=0).on_duplicate_key_update(id=1)
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
            statement = insert(table).values(id=1, revision=0).on_conflict_do_nothing(index_elements=["id"])
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
            statement = insert(table).values(id=1, revision=0).on_conflict_do_nothing(index_elements=["id"])
        else:
            raise RuntimeError("选品类目不支持当前数据库类型")
        await self.db.execute(statement)
        await self.db.execute(update(CategoryCatalogModel).where(CategoryCatalogModel.id == 1).values(
            revision=CategoryCatalogModel.revision + 1,
        ))

    async def rows(self, lock=False):
        query = select(CategoryModel).order_by(CategoryModel.id).execution_options(populate_existing=True)
        if lock:
            query = query.with_for_update()
        return list((await self.db.scalars(query)).all())
