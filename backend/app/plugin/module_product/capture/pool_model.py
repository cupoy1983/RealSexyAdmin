from sqlalchemy import JSON, Boolean, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class CapturedProduct(MappedBase):
    __tablename__ = "epc_captured_product"
    __table_args__ = (
        UniqueConstraint("category_code", "sequence", name="uk_epc_capture_category_sequence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32), unique=True)
    source_url: Mapped[str] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(256))
    category_code: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(String(80), unique=True)
    snapshot: Mapped[dict] = mapped_column(JSON)
    is_deleted: Mapped[bool] = mapped_column(Boolean, server_default=text("0"), default=False)
