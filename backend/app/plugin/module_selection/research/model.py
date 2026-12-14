from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base_model import MappedBase, ModelMixin, UserMixin


class CollectionPlanModel(MappedBase):
    __tablename__ = "selection_collection_plan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    daily_target: Mapped[int] = mapped_column(Integer, default=1000, nullable=False)
    category_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cursor_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    cursors: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    next_category: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    rest_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), nullable=False)


class DailyProductModel(MappedBase):
    __tablename__ = "selection_daily_product"

    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    business_day: Mapped[date] = mapped_column(Date, primary_key=True)
    product_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    observations: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class ResearchTaskModel(ModelMixin, UserMixin):
    __tablename__ = "selection_research_task"

    direction: Mapped[str] = mapped_column(String(160), nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("selection_category.id"), nullable=True, index=True)
    category_path: Mapped[list | None] = mapped_column(JSON, nullable=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    country: Mapped[str] = mapped_column(String(8), nullable=False)
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued", index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), nullable=False)
    active_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="manual", server_default="manual")
    plan_day: Mapped[date | None] = mapped_column(Date, nullable=True)


class ResearchRunModel(ModelMixin, UserMixin):
    __tablename__ = "selection_research_run"

    task_id: Mapped[int] = mapped_column(ForeignKey("selection_research_task.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    lease_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dispatch_state: Mapped[str | None] = mapped_column(String(24), nullable=True, index=True)
    dispatch_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ProductWatchModel(MappedBase):
    __tablename__ = "selection_product_watch"
    __table_args__ = (UniqueConstraint("asin", "postal_code", name="uq_selection_watch_market"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asin: Mapped[str] = mapped_column(String(10), nullable=False)
    postal_code: Mapped[str] = mapped_column(String(5), nullable=False)
    category_id: Mapped[int] = mapped_column(ForeignKey("selection_category.id"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    interval_hours: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    next_due: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    active_task_id: Mapped[int | None] = mapped_column(ForeignKey("selection_research_task.id"), nullable=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), default="focus", server_default="focus", nullable=False)
    managed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(256), nullable=True)


class ProductMaintenancePolicyModel(MappedBase):
    __tablename__ = "selection_product_maintenance_policy"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    category_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    focus_hours: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    candidate_hours: Mapped[int] = mapped_column(Integer, default=168, nullable=False)
    ordinary_hours: Mapped[int] = mapped_column(Integer, default=720, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    owner_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), nullable=False)


class ProductObservationModel(MappedBase):
    __tablename__ = "selection_product_observation"
    __table_args__ = (
        UniqueConstraint("run_id", "asin", name="uq_selection_observation_run"),
        Index("ix_selection_observation_history", "asin", "postal_code", "observed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("selection_research_run.id"), nullable=False)
    asin: Mapped[str] = mapped_column(String(10), nullable=False)
    postal_code: Mapped[str] = mapped_column(String(5), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    category_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keyword: Mapped[str] = mapped_column(String(160), nullable=False)
    price: Mapped[float | None] = mapped_column(Numeric(18, 2), nullable=True)
    rating: Mapped[float | None] = mapped_column(Numeric(3, 2), nullable=True)
    review_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
