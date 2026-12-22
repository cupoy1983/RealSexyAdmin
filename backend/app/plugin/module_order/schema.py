from datetime import UTC, datetime, time

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ConfigUpdateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_purchase_enabled: bool
    payment_start: datetime | None = None
    purchase_window_start: time | None = None
    purchase_window_end: time | None = None
    cli_expires_at: datetime | None = None
    supplier_message: str | None = None
    business_group: str | None = Field(default=None, max_length=256)
    overdue_minutes: int | None = Field(default=None, ge=1, le=1440)

    @field_validator("business_group")
    @classmethod
    def valid_group(cls, value):
        if value and (not value.startswith("cid") or not value.isascii() or any(c.isspace() for c in value)):
            raise ValueError("请填写钉钉群 openConversationId")
        return value or None

    @field_validator("payment_start", "cli_expires_at", mode="after")
    @classmethod
    def normalize_time(cls, value):
        if value is not None:
            if value.tzinfo is None:
                raise ValueError("日期时间必须带时区")
            return value.astimezone(UTC).replace(tzinfo=None)
        return value

    @field_validator("purchase_window_start", "purchase_window_end")
    @classmethod
    def normalize_window(cls, value):
        if value and (value.tzinfo is not None or value.second or value.microsecond):
            raise ValueError("采购时段用北京时间的小时和分钟填写")
        return value


class PollingUpdate(BaseModel):
    seconds: int | None = Field(default=None, ge=30, le=3600)


class AuditRule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    platform: str = Field(pattern=r"^(cainiao|pdd|douyin|jd)$")
    channel_tag: str = Field(default="", max_length=64)
    min_g: int = Field(ge=0, le=99999999, strict=True)
    max_g: int = Field(gt=0, le=100000000, strict=True)
    template_name: str = Field(min_length=1, max_length=128)


class AuditSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    start: str = Field(default="09:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(default="17:30", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    delay_minutes: int = Field(default=10, ge=0, le=1440, strict=True)
    keywords: list[str] = Field(default_factory=list, max_length=100)
    rules: list[AuditRule] = Field(default_factory=list, max_length=200)
    submit_audit: bool = True
    hold_message: bool = True

    @model_validator(mode="after")
    def validate_rules(self):
        if any(not k.strip() or len(k) > 64 for k in self.keywords):
            raise ValueError("请检查备注关键词")
        self.keywords = list(dict.fromkeys(k.strip() for k in self.keywords))
        if self.enabled and not self.rules:
            raise ValueError("开启审单前请先配置模板")
        previous = {}
        for rule in sorted(self.rules, key=lambda r: r.min_g):
            if rule.channel_tag and rule.platform != "cainiao":
                raise ValueError("1688 分销标签仅用于菜鸟规则")
            if rule.platform == "sys" or rule.max_g <= rule.min_g:
                raise ValueError("不支持手工单或无效重量区间")
            key = rule.platform, rule.channel_tag
            if rule.min_g < previous.get(key, 0):
                raise ValueError("同一平台和渠道的重量区间不能重叠")
            previous[key] = rule.max_g
        return self
