from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_keywords(value):
    if not isinstance(value, list):
        raise ValueError("默认关键词须为列表，每条关键词单独填写")
    if len(value) > 20:
        raise ValueError("每个类目最多二十条默认关键词")
    result, seen = [], set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("每条关键词必须为文本")
        item = " ".join(item.split())
        if not 1 <= len(item) <= 160:
            raise ValueError("每条默认关键词须为一到一百六十字符")
        if item.casefold() not in seen:
            result.append(item)
            seen.add(item.casefold())
    return result


class CategoryFields(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    parent_id: int | None = Field(default=None, ge=1)
    sort_order: int = Field(default=0, ge=0, le=9999)
    status: Literal[0, 1] = 0
    search_keyword: str | None = Field(default=None, max_length=160)
    search_keywords: list[str] = Field(default_factory=list, max_length=20)
    source: str = Field(default="manual", min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9_-]*$")
    external_id: str | None = Field(default=None, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def keyword_list(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        if "search_keywords" in value:
            keywords = normalize_keywords(value["search_keywords"])
            first = keywords[0] if keywords else None
            if "search_keyword" in value and (value["search_keyword"] or None) != first:
                raise ValueError("单关键词兼容字段须与多关键词首项一致")
            value.update(search_keywords=keywords, search_keyword=first)
        elif "search_keyword" in value:
            legacy = value["search_keyword"]
            if legacy is not None and not isinstance(legacy, str):
                raise ValueError("默认关键词必须为文本")
            keywords = normalize_keywords([legacy]) if legacy and isinstance(legacy, str) and legacy.strip() else []
            value.update(search_keywords=keywords, search_keyword=keywords[0] if keywords else None)
        return value

    @field_validator("search_keyword", "external_id")
    @classmethod
    def empty_to_none(cls, value):
        return value or None


class CategoryCreateSchema(CategoryFields):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

    @field_validator("code")
    @classmethod
    def canonical_code(cls, value):
        return value.lower()


class CategoryImportRow(CategoryCreateSchema):
    parent_id: None = None
    parent_code: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class CategoryImportSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    csv_text: str = Field(min_length=1, max_length=2_000_000)


class CategoryImportApplySchema(CategoryImportSchema):
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
