from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class CapturedProduct(MappedBase):
    __tablename__ = "epc_captured_product"
    __table_args__ = (UniqueConstraint("category_code", "sequence", name="uk_epc_capture_category_sequence"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32), unique=True)
    source_url: Mapped[str] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(256))
    category_code: Mapped[str] = mapped_column(String(64))
    category_revision: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    sequence: Mapped[int] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(String(80), unique=True)
    snapshot: Mapped[dict] = mapped_column(JSON)
    is_deleted: Mapped[bool] = mapped_column(Boolean, server_default=text("0"), default=False)

    category_path: Mapped[list | None] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    code_sync_status: Mapped[str] = mapped_column(String(16), default="not_linked", server_default="not_linked")
    code_sync_error: Mapped[str | None] = mapped_column(String(256))


class CapturedSku(MappedBase):
    __tablename__ = "epc_captured_product_sku"
    __table_args__ = (
        UniqueConstraint("product_id", "source_sku_id", name="uk_pool_source_sku"),
        UniqueConstraint("product_id", "source_spec_id", name="uk_pool_source_spec"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("epc_captured_product.id"), index=True)
    sku_code: Mapped[str] = mapped_column(String(100), unique=True)
    source_sku_id: Mapped[str | None] = mapped_column(String(64))
    source_spec_id: Mapped[str | None] = mapped_column(String(128))
    source_spec_name: Mapped[str] = mapped_column(String(1000))
    sku_name: Mapped[str] = mapped_column(String(256))
    image_url: Mapped[str | None] = mapped_column(Text)
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    original_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    sort_order: Mapped[int] = mapped_column(Integer)
    created_time: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_time: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))


class ProductCategoryReview(MappedBase):
    __tablename__ = "epc_product_category_review"
    __table_args__ = (
        CheckConstraint("state IN ('abnormal','reviewed')", name="ck_epc_product_category_review_state"),
        Index("ix_epc_product_category_review_state", "state"),
    )

    product_id: Mapped[int] = mapped_column(ForeignKey("epc_captured_product.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    review_complete: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    reason: Mapped[str] = mapped_column(String(512))
    resolution: Mapped[str | None] = mapped_column(String(240))


class CodeOwner(MappedBase):
    """库内归属存本地主键，快麦归属存快麦系统 ID。"""

    __tablename__ = "epc_product_code_owner"
    __table_args__ = (CheckConstraint("owner_type IN ('library','kuaimai')", name="ck_epc_product_code_owner_type"),)
    owner_type: Mapped[str] = mapped_column(String(16), primary_key=True, default="library", server_default="library")
    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    product_id: Mapped[int] = mapped_column(BigInteger, index=True)
    sku_id: Mapped[int | None] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), index=True)
