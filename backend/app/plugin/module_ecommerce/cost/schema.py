from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.core.base_schema import BaseQueryParam, BaseSchema, UserByQueryParam, UserBySchema


class CostDetailCreateSchema(BaseModel):
    """录入间接成本：总额 + 期数 + 归属 + 起始月，按分期生成 N 条月度明细。"""

    amount: Decimal = Field(..., gt=0, description="总额（正数、最多 2 位小数，第 3 位非零拒收）")
    periods: int = Field(default=1, ge=1, description="期数（默认 1 期，从起始月向后摊）")
    cost_month: str = Field(..., min_length=7, max_length=7, description="起始归属月(YYYY-MM)")
    cost_type: str = Field(..., min_length=1, max_length=64, description="成本类型(字典 value)")
    store_id: int | None = Field(default=None, ge=1, description="归属店铺ID（固定类必填，分摊类留空）")
    tag_id: int | None = Field(default=None, ge=1, description="归集负责人ID（分摊类必填，固定类留空）")
    remark: str | None = Field(default=None, max_length=255, description="备注（其他类型必填）")


class CostDetailUpdateSchema(CostDetailCreateSchema):
    """修改间接成本：按 installment_group 整组重建，重摊旧月∪新月。"""


class CostDetailOutSchema(BaseSchema, UserBySchema):
    """成本明细响应模型"""

    model_config = ConfigDict(from_attributes=True)

    installment_group: str = Field(description="分期整组单位(uuid)")
    cost_month: str = Field(description="本期归属月(YYYY-MM)")
    period_index: int = Field(description="期序(1-based)")
    periods: int = Field(description="总期数")
    total_amount: Decimal = Field(description="总额")
    amount: Decimal = Field(description="本期金额")
    cost_type: str = Field(description="成本类型(字典 value)")
    nature: str = Field(description="性质(apportion:分摊 fixed:店铺固定)")
    store_id: int | None = Field(description="归属店铺ID")
    tag_id: int | None = Field(description="归集负责人ID")
    source: str = Field(description="来源")
    remark: str | None = Field(description="备注")


class CostDetailQueryParam(BaseQueryParam, UserByQueryParam):
    """成本明细查询参数"""

    cost_month: str | None = Field(None, description="归属月", json_schema_extra={"q": "eq"})
    nature: str | None = Field(None, description="性质", json_schema_extra={"q": "eq"})
    cost_type: str | None = Field(None, description="成本类型", json_schema_extra={"q": "eq"})
    store_id: int | None = Field(None, description="归属店铺ID", json_schema_extra={"q": "eq"})
    tag_id: int | None = Field(None, description="归集负责人ID", json_schema_extra={"q": "eq"})
    installment_group: str | None = Field(None, description="分期整组", json_schema_extra={"q": "eq"})


class CostAllocationOutSchema(BaseSchema, UserBySchema):
    """成本分摊结果响应模型"""

    model_config = ConfigDict(from_attributes=True)

    cost_month: str = Field(description="归属月(YYYY-MM)")
    cost_detail_id: int = Field(description="成本明细ID")
    store_id: int = Field(description="店铺ID")
    allocated_amount: Decimal = Field(description="分摊金额(精确到分)")


class CostAllocationQueryParam(BaseQueryParam, UserByQueryParam):
    """成本分摊结果查询参数"""

    cost_month: str | None = Field(None, description="归属月", json_schema_extra={"q": "eq"})
    store_id: int | None = Field(None, description="店铺ID", json_schema_extra={"q": "eq"})
    cost_detail_id: int | None = Field(None, description="成本明细ID", json_schema_extra={"q": "eq"})