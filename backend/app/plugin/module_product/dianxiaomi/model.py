from sqlalchemy import JSON, Boolean, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class DianxiaomiShopMapping(MappedBase):
    """保留已部署的历史表结构，店小秘工作流现在直接使用店铺名称。"""

    __tablename__ = "epc_dianxiaomi_shop_mapping"
    __table_args__ = (
        UniqueConstraint("account_key", "system_store_id", name="uk_dx_account_store"),
        UniqueConstraint("account_key", "platform", "target_shop_name", name="uk_dx_account_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    system_store_id: Mapped[int] = mapped_column(Integer, nullable=False)
    account_key: Mapped[str] = mapped_column(String(32), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    target_shop_name: Mapped[str] = mapped_column(String(128), nullable=False)
    draft_shop_name: Mapped[str | None] = mapped_column(String(128), nullable=True)


class CategoryMapping(MappedBase):
    __tablename__ = "epc_platform_category_mapping"
    __table_args__ = (UniqueConstraint("platform", "category_code", "leaf_id", name="uk_epc_category_leaf"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category_code: Mapped[str] = mapped_column(String(64))
    platform: Mapped[str] = mapped_column(String(32))
    path: Mapped[str] = mapped_column(String(512))
    leaf_id: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean)


class CategoryCatalog(MappedBase):
    __tablename__ = "epc_platform_category_catalog"

    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    sync_key: Mapped[str] = mapped_column(String(32))
    nodes: Mapped[dict] = mapped_column(JSON)
