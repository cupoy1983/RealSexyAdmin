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
    refresh_record_id: str | None = Field(default=None, min_length=1, max_length=128)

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
        if self.refresh_record_id and (
            self.listings is None or len(self.source_urls) != 1 or len(self.shops) != 1
        ):
            raise ValueError("复用记录必须提供单个商品、目标店铺及刊登资料")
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

            db.execute("""CREATE TABLE IF NOT EXISTS listing_field_issues (
                job_id TEXT, item_no INTEGER, issue_no INTEGER, finished_at REAL, owner TEXT,
                platform TEXT, category TEXT, shop TEXT, source_url TEXT, record_id TEXT,
                sku TEXT, field TEXT, reason TEXT, outcome TEXT,
                PRIMARY KEY(job_id, item_no, issue_no))""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS archive_listing_issues
                AFTER UPDATE OF state ON jobs
                WHEN NEW.state='succeeded' AND OLD.state='running'
                BEGIN
                    INSERT INTO listing_field_issues
                        (job_id,item_no,issue_no,finished_at,owner,platform,category,shop,
                         source_url,record_id,sku,field,reason,outcome)
                    SELECT NEW.id,i.key,e.key,NEW.updated,NEW.owner,
                        json_extract(i.value,'$.shop.platform'),
                        coalesce(nullif(json_extract(i.value,'$.category'),''),'未获取'),
                        json_extract(i.value,'$.shop.shop_id'),json_extract(i.value,'$.source_url'),
                        json_extract(i.value,'$.record_id'),json_extract(e.value,'$.sku'),
                        json_extract(e.value,'$.field'),
                        coalesce(nullif(json_extract(e.value,'$.message'),''),'未提供具体原因'),
                        json_extract(i.value,'$.state')
                    FROM json_each(NEW.result,'$.items') i, json_each(i.value,'$.issues') e
                    WHERE e.type='object';
                END""")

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

    async def recheck_pending(self, owner, job_id, verify):
        """Only reconcile a single uncertain readback after independent, read-only verification.

        Keep the original failure in listing_field_issues. Never replay the write or
        hold a SQLite transaction while the browser is open.
        """
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE owner=? AND id=? AND state='succeeded'",
                             (owner, job_id)).fetchone()
        if not row or not row["result"]:
            raise ValueError("没有可回查的批次")
        result = json.loads(row["result"])
        item, = result["items"]
        request = json.loads(row["request"])
        target, = request["shops"]
        source, = request["source_urls"]
        record = item.get("record_id")
        if (item["state"] != "check_required" or not record or item["source_url"] != source
                or item["shop"] != {"platform": target["platform"], "shop_id": target["name"]}
                or target["platform"] != "aliexpress_full"
                or request.get("refresh_record_id", record) != record
                or not request["listings"][source].get("listing")
                or any(issue["field"] != "保存后回查" for issue in item.get("issues", []))):
            raise ValueError("只允许复核身份明确且仅保存后回查未确认的商品")
        if await verify(request, record, item.get("category")) != record:
            raise ValueError("回查未通过，保留原结果")
        item.update(state="pending", issues=[], verified_at=self.clock())
        with self.connection() as db:
            changed = db.execute(
                "UPDATE jobs SET result=?,updated=? WHERE id=? AND owner=? AND state='succeeded' "
                "AND result=? AND fingerprint=?",
                (json.dumps(result, ensure_ascii=False), item["verified_at"], job_id, owner,
                 row["result"], row["fingerprint"]),
            ).rowcount
            if changed != 1:
                raise ValueError("批次已变化，放弃更新")
        return result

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
