"""平台采集会话入参：本仓代理只做校验与转发，不落库、不保存登录态。"""

from pydantic import BaseModel, Field


class SessionScopeSchema(BaseModel):
    """会话作用域：执行端 + 平台 + 账号别名（别名不是真实平台账号）。"""

    collector_id: str = Field(min_length=1, max_length=128, description="执行端标识，来自 capabilities")
    platform: str = Field(min_length=1, max_length=64, description="平台，本期固定 1688")
    account: str = Field(min_length=1, max_length=128, description="账号别名，全公司一个")


class SessionCheckSchema(SessionScopeSchema):
    """用户点「检查会话」时 force=true，跳过 60 秒缓存做一次实际平台访问。"""

    force: bool = Field(default=False, description="是否强制实际检查")
