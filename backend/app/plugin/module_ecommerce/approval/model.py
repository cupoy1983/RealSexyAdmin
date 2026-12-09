from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase


class ApprovalModel(MappedBase):
    """钉钉审批台账。归属月为空表示审批尚未通过。"""

    __tablename__ = "ecommerce_dingtalk_approval"

    instance_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    template_name: Mapped[str] = mapped_column(String(64))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    accounting_month: Mapped[str | None] = mapped_column(String(7), index=True)
    form: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
