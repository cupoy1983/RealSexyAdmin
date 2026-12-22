"""映射输入仅接受本地商品、平台商品与用户选择，不接收平台原始写入数据。"""

import re
from decimal import Decimal
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator


def product_id(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[0-9]+", value):
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname not in {"detail.1688.com", "m.1688.com"}:
            raise ValueError("请输入 1688 商品链接或数字商品 ID")
        match = re.fullmatch(r"/offer/([0-9]+)\.html", parsed.path)
        if not match:
            raise ValueError("链接须为 1688 商品 offer 页面")
        value = match[1]
    if not 0 < int(value) <= 9223372036854775807:
        raise ValueError("1688 商品 ID 超出有效范围")
    return str(int(value))


class PrepareSchema(BaseModel):
    item_id: int = Field(gt=0)
    source: str = Field(min_length=1, max_length=1024)

    @field_validator("source")
    @classmethod
    def normalize_source(cls, value: str) -> str:
        return product_id(value)


class SelectionSchema(BaseModel):
    spec_id: str = Field(max_length=128)
    sku_outer_id: str = Field(min_length=1, max_length=64)
    mode: Literal["keep", "replace"] = "keep"


class SubmitSchema(BaseModel):
    token: str = Field(pattern=r"^[a-f0-9]{32}$")
    selections: list[SelectionSchema] = Field(min_length=1, max_length=200)


class LocalProcurementSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: int = Field(gt=0)
    sku_code: str = Field(min_length=1, max_length=128)
    delivery_mode: Literal["unset", "self", "dropship"]
    cost_price: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=8)
    target_key: str | None = Field(default=None, min_length=1, max_length=256)
