"""平台采集会话入参：本仓只做校验与业务翻译，不落库、不保存登录态。"""

from uuid import UUID

from pydantic import BaseModel, Field


class SessionScopeSchema(BaseModel):
    """会话作用域：平台 + 账号别名（别名不是真实平台账号，全公司一个）。"""

    platform: str = Field(min_length=1, max_length=32, description="平台，本期固定 1688")
    session_name: str = Field(min_length=1, max_length=48, description="账号别名，默认 default")


class SessionCheckSchema(SessionScopeSchema):
    """用户点「检查会话」时 force=true，跳过 60 秒缓存做一次实际平台访问。"""

    force: bool = Field(default=False, description="是否强制实际检查")


class JobSubmitSchema(BaseModel):
    """提交一条 1688 采集任务：只收链接与账号别名，平台固定 1688、单条、不批量。"""

    url: str = Field(min_length=10, max_length=2048, description="1688 商品详情链接")
    session_name: str = Field(min_length=1, max_length=48, description="账号别名，须先登录有效")
    refresh: bool = Field(
        default=False,
        description="重新采集：不复用上次结果（换一个幂等键，让 collector 重新访问 1688）",
    )
    request_id: UUID | None = None


class CurrentProductSchema(BaseModel):
    """按「平台 + 商品链接」读取已有成功结果；不含会话名（handoff 第 1 条）。"""

    platform: str = Field(min_length=1, max_length=32, description="平台，本期固定 1688")
    url: str = Field(min_length=10, max_length=2048, description="1688 商品详情链接")
