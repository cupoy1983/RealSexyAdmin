from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CollectionRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    keyword: str = Field(min_length=1, max_length=160)
    target_asins: list[str] = Field(default_factory=list, max_length=20)
    postal_code: str = Field(default="10001", pattern=r"^\d{5}$")
    max_pages: int = Field(default=2, ge=1, le=3)
    max_products: int = Field(default=5, ge=1, le=20)
    interval_seconds: float = Field(default=3, ge=2, le=60)
    start_page: int = Field(default=1, ge=1, le=100)
    exclude_product_ids: list[str] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def valid_exclusions(self):
        import re

        if (len(set(self.target_asins)) != len(self.target_asins) or len(self.target_asins) > self.max_products
                or any(not re.fullmatch(r"[A-Z0-9]{10}", item) for item in self.target_asins)
                or (self.target_asins and self.exclude_product_ids)):
            raise ValueError("详情跟踪须提供不重复的有效 ASIN，且不可与搜索排除条件混用")
        if any(not re.fullmatch(r"[A-Z0-9]{10}", item) for item in self.exclude_product_ids):
            raise ValueError("排除商品标识须为有效 ASIN")
        return self


class ObservationMetric(BaseModel):
    """一个指标只表达一种口径；阈值提示不转换成精确销量。"""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["purchase_hint", "rank", "estimated_sales", "actual_sales", "search_demand"]
    raw: str = Field(min_length=1, max_length=4000)
    source: str = Field(min_length=1, max_length=40)
    value: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    period_start: datetime | None = None
    period_end: datetime | None = None
    basis: Literal["display_text", "estimate", "exact", "lower_bound"] = "display_text"

    @model_validator(mode="after")
    def valid_semantics(self):
        if self.kind in {"actual_sales", "estimated_sales"}:
            expected = "exact" if self.kind == "actual_sales" else "estimate"
            if self.basis != expected or self.value is None or not self.period_start or not self.period_end:
                raise ValueError("销量指标须明确数值、统计周期和成交／估算口径")
        if (self.period_start is None) != (self.period_end is None):
            raise ValueError("统计周期必须同时提供起止时间")
        if self.period_start is not None:
            if self.period_start.tzinfo is None or self.period_end.tzinfo is None or self.period_end < self.period_start:
                raise ValueError("统计周期须带时区且结束不早于开始")
        if self.kind == "purchase_hint" and (self.value is not None or self.basis != "display_text"):
            raise ValueError("购买提示保留原文，不作为精确数量")
        return self


class ProductObservation(BaseModel):
    """跨站公共观测结构；站点适配器负责更严格的标识与链接校验。"""

    platform: str = Field(min_length=1, max_length=32)
    country: str = Field(min_length=2, max_length=8)
    product_id: str = Field(min_length=1, max_length=160)
    data_source: str = Field(min_length=1, max_length=40)
    parser_version: str = Field(min_length=1, max_length=64)
    raw_fields: dict[str, str | list[str] | None] = Field(default_factory=dict)
    field_sources: dict[str, Literal["search", "detail"]] = Field(default_factory=dict)
    metrics: list[ObservationMetric] = Field(default_factory=list)
    quality_flags: list[Literal["missing_fields", "detail_failed", "detail_blocked"]] = Field(default_factory=list)
    title: str
    url: str
    image_url: str | None = None
    price: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    price_raw: str | None = None
    rating: float | None = Field(default=None, ge=0, le=5)
    review_count: int | None = Field(default=None, ge=0)
    detail_status: str = "not_requested"
    missing_fields: list[str] = Field(default_factory=list)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MarketProduct(ProductObservation):
    data_source: Literal["amazon"] = "amazon"
    parser_version: str = Field(default="amazon-v1", min_length=1, max_length=64)
    platform: Literal["amazon"] = "amazon"
    country: Literal["US"] = "US"
    asin: str = Field(pattern=r"^[A-Z0-9]{10}$")
    currency: Literal["USD"] | None = None
    recent_purchase_raw: str | None = None
    rank_raw: str | None = None
    variant_asins: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def amazon_identity(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            if "product_id" not in value:
                value["product_id"] = value.get("asin")
            if value.get("product_id") != value.get("asin"):
                raise ValueError("Amazon 商品标识须与 ASIN 一致")
        return value


class CollectionIssue(BaseModel):
    retry_after_seconds: int | None = Field(default=None, ge=0, le=86400)
    stage: str
    code: str
    message: str
    asin: str | None = None
    diagnostic_ref: str | None = Field(default=None, max_length=160, pattern=r"^task-\d+/run-\d+/[A-Za-z0-9_-]+$")


RETRY_REASON_PATTERN = r"^[a-z][a-z0-9_]{0,47}$"


class CollectionResult(BaseModel):
    retry_reason: str | None = Field(
        default=None,
        pattern=RETRY_REASON_PATTERN,
        exclude_if=lambda value: value is None,
    )

    assistance_requested: bool = False
    assistance_resolved: bool = False
    assistance_outcome: Literal["resolved", "timeout", "local_error", "stopped", "blocked"] | None = None
    protocol_version: Literal[1, 2] = 1
    data_source: Literal["amazon"] = "amazon"
    engine: Literal["edge", "crawlee", "playwright"] = "edge"
    request: CollectionRequest
    status: Literal["completed", "partial", "blocked", "failed"] = "failed"
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    delivery_verified: bool = False
    delivery_text: str | None = None
    pages_collected: int = 0
    products: list[MarketProduct] = Field(default_factory=list)
    issues: list[CollectionIssue] = Field(default_factory=list)
    next_page: int | None = Field(default=None, ge=1, le=101)
    search_exhausted: bool = False
