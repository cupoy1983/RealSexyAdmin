"""来源标识独立于可重建的商品副本，以快麦业务标识关联。"""
from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class SourceModel(MappedBase):
    __tablename__ = "epc_1688_source"
    __table_args__ = (UniqueConstraint("product_id", "sys_item_id", name="uk_epc_source_product_item"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_url: Mapped[str] = mapped_column(String(160), nullable=False)
    title: Mapped[str | None] = mapped_column(String(1000), nullable=True, comment="1688 原始商品标题")
    sys_item_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    outer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sku_links: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    mapping_state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    mapping_message: Mapped[str] = mapped_column(String(512), nullable=False, default="")


class MirrorModel(MappedBase):
    """快麦采购侧规格记录的白名单副本，包含未映射规格。"""
    __tablename__ = "epc_1688_mapping"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    sys_item_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class MirrorStateModel(MappedBase):
    __tablename__ = "epc_1688_mapping_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    row_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str] = mapped_column(String(512), default="", nullable=False)
