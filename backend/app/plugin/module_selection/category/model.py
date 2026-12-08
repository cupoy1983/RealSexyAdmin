from sqlalchemy import JSON, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase, ModelMixin, UserMixin


class CategoryCatalogModel(MappedBase):
    """事务内串行维护类目树，避免并发移动节点形成环。"""

    __tablename__ = "selection_category_catalog"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class CategoryModel(ModelMixin, UserMixin):
    __tablename__ = "selection_category"

    code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("selection_category.id"), nullable=True, index=True)
    sibling_key: Mapped[str] = mapped_column(String(256), nullable=False, unique=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    search_keyword: Mapped[str | None] = mapped_column(String(160), nullable=True)
    search_keywords: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
