from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.plugin.module_selection.collection.schema import RETRY_REASON_PATTERN, CollectionRequest, CollectionResult

from .assistance_schema import AssistanceFrame


class ResearchCreateSchema(CollectionRequest):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    category_id: int = Field(ge=1)
    keyword: str | None = Field(default=None, min_length=1, max_length=160)
    platform: Literal["amazon"] = "amazon"
    country: Literal["US"] = "US"


class ResearchQuerySchema(BaseModel):
    keyword: str | None = Field(default=None, max_length=160)
    category_id: int | None = Field(default=None, ge=1)
    status: Literal["queued", "running", "completed", "partial", "blocked", "failed", "cancelled"] | None = None


class LeaseSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=32, max_length=128)
    secret: AssistanceFrame | None = None
    retry_notice: str | None = Field(default=None, pattern=RETRY_REASON_PATTERN)


class ClaimSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal[1, 2] = 1
    sources: list[str] = Field(default_factory=lambda: ["amazon"], min_length=1, max_length=10)
    markets: list[str] = Field(default_factory=lambda: ["amazon:US"], min_length=1, max_length=10)
    features: list[Literal["search_cursor_v1", "product_watch_v1"]] = Field(default_factory=list, max_length=2)


class CollectionPlanSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    enabled: bool = False
    daily_target: int = Field(default=1000, ge=1, le=1000)
    category_ids: list[int] = Field(default_factory=list, max_length=200)

    @field_validator("category_ids")
    @classmethod
    def valid_categories(cls, value):
        if any(item < 1 for item in value) or len(set(value)) != len(value):
            raise ValueError("类目必须为不重复的有效标识")
        return value


class CollectorRefreshSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1, max_length=8192)


class ResultSubmitSchema(LeaseSchema):
    result: CollectionResult

    @field_validator("result", mode="before")
    @classmethod
    def require_observation_times(cls, value):
        if isinstance(value, dict):
            if not value.get("started_at"):
                raise ValueError("批次必须提供采集开始时间")
            if any(not product.get("observed_at") for product in value.get("products", [])):
                raise ValueError("每条商品必须提供原始观测时间")
        return value


class WatchSaveSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asin: str = Field(pattern=r"^[A-Z0-9]{10}$")
    postal_code: str = Field(default="10001", pattern=r"^\d{5}$")
    category_id: int = Field(ge=1)
    enabled: bool = False
    interval_hours: int = Field(default=24, ge=1, le=720)
    revision: int = Field(default=0, ge=0)


class ProductQuerySchema(BaseModel):
    category_id: int | None = Field(default=None, ge=1)
    keyword: str | None = Field(default=None, max_length=160)
    text: str | None = Field(default=None, max_length=160)
    postal_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    price_min: Decimal | None = Field(default=None, ge=0)
    price_max: Decimal | None = Field(default=None, ge=0)
    rating_min: float | None = Field(default=None, ge=0, le=5)
    reviews_min: int | None = Field(default=None, ge=0)
    reviews_max: int | None = Field(default=None, ge=0)
    watching: bool | None = None
    tier: Literal["focus", "candidate", "ordinary"] | None = None


class MaintenancePolicySchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    enabled: bool = False
    category_ids: list[int] = Field(default_factory=list, max_length=200)
    focus_hours: int = Field(default=24, ge=1, le=720)
    candidate_hours: int = Field(default=168, ge=1, le=720)
    ordinary_hours: int = Field(default=720, ge=1, le=720)
    max_retries: int = Field(default=3, ge=0, le=5)

    @model_validator(mode="after")
    def validate_policy(self):
        if any(key < 1 for key in self.category_ids) or len(set(self.category_ids)) != len(self.category_ids):
            raise ValueError("请选择不重复的有效类目")
        if not self.focus_hours <= self.candidate_hours <= self.ordinary_hours:
            raise ValueError("重点更新间隔不能长于候选，候选不能长于普通商品")
        return self


class MaintenanceProductSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asin: str = Field(pattern=r"^[A-Z0-9]{10}$")
    postal_code: str = Field(default="10001", pattern=r"^\d{5}$")
    category_id: int = Field(ge=1)
    tier: Literal["focus", "candidate", "ordinary"]
    revision: int = Field(default=0, ge=0)
    retry_now: bool = False
