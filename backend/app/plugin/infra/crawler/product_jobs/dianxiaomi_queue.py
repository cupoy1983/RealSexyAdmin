"""持久化店小秘批次，开关只拦截尚未开始的批次。"""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.plugin.module_product.dianxiaomi_workflow import ListingPreparation

from .schema import ProductReference
from .store import JobStore


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    platform: Literal["aliexpress_full", "coupang"]
    name: str = Field(min_length=1, max_length=128)
    draft_name: str = Field(min_length=1, max_length=128)


class ClaimBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_urls: list[str] = Field(min_length=1, max_length=30)
    shops: list[Target] = Field(min_length=1, max_length=10)
    listings: dict[str, ListingPreparation] | None = None

    @model_validator(mode="after")
    def normalize(self):
        self.source_urls = list(dict.fromkeys(
            ProductReference(platform="1688", url=url).url for url in self.source_urls
        ))
        if len({(shop.platform, shop.name) for shop in self.shops}) != len(self.shops):
            raise ValueError("目标店铺重复")
        if len({(shop.platform, shop.draft_name) for shop in self.shops}) != len(self.shops):
            raise ValueError("两家店铺不能使用同一个采集箱")
        if self.listings is not None and (
            set(self.listings) != set(self.source_urls) or any(shop.platform != "aliexpress_full" for shop in self.shops)
        ):
            raise ValueError("待发布资料必须对应本批商品和速卖通全托管店铺")
        return self


class ClaimSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)


class ClaimQueue(JobStore):
    def __init__(self, path):
        super().__init__(path, index_results=False, capacity=100)
        with self.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS queue_switch (id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO queue_switch VALUES (1, 0)")

    def same_request(self, existing, requested):
        # A retry can regenerate AI copy. The original queued snapshot remains authoritative.
        return (
            (existing.get("listings") is None) == (requested.get("listings") is None)
            and {k: v for k, v in existing.items() if k != "listings"}
            == {k: v for k, v in requested.items() if k != "listings"}
        )

    def metadata(self, row, *, db=None, include_result=False):
        value = super().metadata(row, db=db, include_result=include_result)
        value["to_pending"] = value.pop("listings", None) is not None or value.get("to_pending", False)
        return value

    def set_enabled(self, enabled):
        with self.connection() as db:
            db.execute("UPDATE queue_switch SET enabled=? WHERE id=1", (int(enabled),))

    def overview(self, owner):
        with self.connection() as db:
            enabled = db.execute("SELECT enabled FROM queue_switch WHERE id=1").fetchone()[0]
            rows = db.execute("SELECT * FROM jobs WHERE owner=? ORDER BY created DESC LIMIT 20", (owner,))
            jobs = [self.metadata(row, db=db) for row in rows]
        return {"enabled": bool(enabled), "jobs": jobs}

    def claim(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT enabled FROM queue_switch WHERE id=1").fetchone()[0]:
                return None
            row = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET state='running',updated=? WHERE id=?", (self.clock(), row["id"]))
            return {"job_id": row["id"], "owner": row["owner"], "request": json.loads(row["request"])}
