"""持久化店小秘批次，开关只拦截尚未开始的批次。"""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.plugin.module_product.dianxiaomi_workflow import ListingPreparation

from .schema import JobError, ProductReference
from .store import JobStore

DELETABLE_STATES = {"failed", "succeeded", "needs_login"}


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


class Preparation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preparation: Literal["reserve", "heartbeat", "ready", "fail"]
    batch: ClaimBatch
    job_id: str = Field(max_length=32)
    refresh: str | None = Field(default=None, min_length=1, max_length=128)


class ClaimSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)


def item_key(item):
    return item["source_url"], item["shop"]["platform"], item["shop"]["shop_id"]


class ClaimQueue(JobStore):
    def __init__(self, path):
        super().__init__(path, index_results=False, capacity=100)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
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

            # Keep verified identities beyond the retention window of full job payloads.
            db.execute("""CREATE TABLE IF NOT EXISTS pending_records (
                owner TEXT, url TEXT, platform TEXT, shop TEXT, record TEXT, verified REAL,
                PRIMARY KEY(owner,url,platform,shop))""")
            index_items = """
                INSERT INTO pending_records
                SELECT owner,json_extract(i.value,'$.source_url'),json_extract(i.value,'$.shop.platform'),
                       json_extract(i.value,'$.shop.shop_id'),json_extract(i.value,'$.record_id'),updated
                FROM jobs AS j, json_each(j.result,'$.items') AS i
                WHERE j.state='succeeded' AND json_extract(i.value,'$.state') IN ('pending','pending_existing')
                  AND length(json_extract(i.value,'$.record_id'))>0
                  AND json_extract(i.value,'$.shop.shop_id') IS NOT NULL
                  AND json_extract(i.value,'$.source_url') IS NOT NULL
            """
            upsert = """
                ON CONFLICT(owner,url,platform,shop) DO UPDATE SET record=excluded.record,verified=excluded.verified
                WHERE excluded.verified >= pending_records.verified
            """
            db.execute("DROP TRIGGER IF EXISTS remember_pending")
            db.execute("""CREATE TRIGGER remember_pending AFTER UPDATE OF result ON jobs
                       WHEN NEW.state='succeeded' AND NEW.request=OLD.request BEGIN """ + index_items + " AND j.id=NEW.id " + upsert + "; END")
            db.execute("CREATE TABLE IF NOT EXISTS pending_backfill (version INTEGER PRIMARY KEY)")
            if db.execute("INSERT OR IGNORE INTO pending_backfill VALUES(1)").rowcount:
                db.execute(index_items + upsert)

    def preflight(self, owner, batch):
        with self.connection() as db:
            db.execute("BEGIN")
            return {"matches": self.local_matches(db, owner, batch.model_dump())}

    @staticmethod
    def local_matches(db, owner, request):
        history = {}
        for url, platform, shop, identifier, busy in db.execute("""
            SELECT u.value,s.value->>'platform',s.value->>'name',j.id,j.state IN ('queued','running')
            FROM jobs j,json_each(j.request,'$.source_urls') u,json_each(j.request,'$.shops') s
            WHERE j.owner=? AND NOT EXISTS (
                SELECT 1 FROM json_each(j.request,'$.removed') removed
                WHERE removed.value->>0=u.value
                  AND removed.value->>1=s.value->>'platform'
                  AND removed.value->>2=s.value->>'name'
            )
            ORDER BY j.state IN ('queued','running') DESC,j.updated DESC,j.id DESC
        """, (owner,)):
            history.setdefault((url, platform, shop), (identifier, bool(busy)))
        records = {(url, platform, shop): record for url, platform, shop, record in db.execute(
            "SELECT url,platform,shop,record FROM pending_records WHERE owner=?", (owner,)
        )}
        matches = []
        for url in request["source_urls"]:
            for shop in request["shops"]:
                key = url, shop["platform"], shop["name"]
                identifier, busy = history.get(key, (None, False))
                if identifier or key in records:
                    matches.append(dict(url=url, platform=key[1], name=key[2],
                                        busy=busy, record=records.get(key), batch_id=identifier))
        return matches

    def check_new_submission(self, db, owner, request):
        matches = self.local_matches(db, owner, request)
        if request.get("refresh_record_id"):
            if any(match["busy"] for match in matches):
                raise JobError(409, "claim_already_exists")
            return
        if matches:
            raise JobError(409, "claim_already_exists")

    def update_preparation(self, owner, key, identifier, request, action):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE owner=? AND idem=? AND id=? AND state='queued'",
                             (owner, key, identifier)).fetchone()
            old = json.loads(row["request"]) if row else {}
            if action != "ready":
                old.pop("refresh_record_id", None)
            if not old.pop("preparing", False) or old != {
                **{k: v for k, v in request.items() if k != "listings"}, "save_mode": "overwrite"
            }:
                raise JobError(409, "preparation_conflict")
            if action == "ready" and request.get("listings"):
                old["listings"] = request["listings"]
                db.execute("UPDATE jobs SET request=?,updated=? WHERE id=?", (json.dumps(old), self.clock(), identifier))
            elif action == "fail":
                db.execute("UPDATE jobs SET state='failed',reason='preparation_failed',updated=? WHERE id=?",
                           (self.clock(), identifier))
            elif action == "heartbeat":
                db.execute("UPDATE jobs SET updated=? WHERE id=?", (self.clock(), identifier))
            else:
                raise JobError(422, "invalid_preparation")
            return {"job_id": identifier}

    def report(self, identifier, message):
        with self.connection() as db:
            db.execute("UPDATE jobs SET reason=?,updated=? WHERE id=? AND state='running'",
                       (message, self.clock(), identifier))

    def same_request(self, existing, requested):
        if requested.get("preparing"):
            return {k: v for k, v in existing.items() if k not in ("preparing", "listings")} == {
                k: v for k, v in requested.items() if k != "preparing"
            }
        # A retry can regenerate AI copy. The original queued snapshot remains authoritative.
        return (
            (existing.get("listings") is None) == (requested.get("listings") is None)
            and {k: v for k, v in existing.items() if k != "listings"}
            == {k: v for k, v in requested.items() if k != "listings"}
        )

    def metadata(self, row, *, db=None, include_result=False):
        value = super().metadata(row, db=db, include_result=include_result)
        value["to_pending"] = value.pop("listings", None) is not None or value.get("to_pending", False)
        if value.pop("preparing", False):
            value["to_pending"] = True
            if row["state"] == "queued":
                value.update(state="preparing", progress="AI 资料生成中")
        if row["state"] == "running":
            value["progress"] = row["reason"]
        if row["state"] == "failed" and row["reason"] == "preparation_failed":
            value["progress"] = "资料生成或提交失败"
        if row["state"] == "succeeded" and row["result"] and value["to_pending"]:
            items = json.loads(row["result"]).get("items", [])
            count = sum(item.get("state") in ("pending", "pending_existing") for item in items)
            if items:
                value["progress"] = "已完成" if count == len(items) else f"已核实 {count}/{len(items)}，请查看结果"
        removed = set(map(tuple, value.pop("removed", [])))
        if removed:
            shops = value["shops"]
            urls = value["source_urls"]
            remaining = {(u, s["platform"], s["name"]) for u in urls for s in shops} - removed
            value["source_urls"] = [u for u in urls if any(k[0] == u for k in remaining)]
            value["shops"] = [s for s in shops if any(k[1:] == (s["platform"], s["name"]) for k in remaining)]
        value["can_delete"] = row["state"] in DELETABLE_STATES
        return value

    def _deletion_snapshot(self, db, owner, identifier, selection):
        row = db.execute("SELECT * FROM jobs WHERE owner=? AND id=?", (owner, identifier)).fetchone()
        if not row or row["state"] not in DELETABLE_STATES:
            raise ValueError("批次不存在或尚未结束")
        request = json.loads(row["request"])
        keys = {(u, s["platform"], s["name"]) for u in request["source_urls"] for s in request["shops"]}
        keys.difference_update(map(tuple, request.get("removed", [])))
        if not keys or (selection and selection not in keys):
            raise ValueError("商品或店铺已变化，请刷新队列")
        selected = {selection} if selection else keys
        result = json.loads(row["result"] or "{}")
        items = result.get("items", [])
        if selection and not any(item_key(i) == selection for i in items):
            raise ValueError("未找到对应结果")
        pending = {}
        for key in selected:
            record = db.execute("SELECT record,verified FROM pending_records WHERE owner=? AND url=? AND platform=? AND shop=?",
                                (owner, *key)).fetchone()
            pending[key] = tuple(record) if record else None
        for active in db.execute("SELECT request FROM jobs WHERE owner=? AND state IN ('queued','running')", (owner,)):
            task = json.loads(active[0])
            if any((u, s["platform"], s["name"]) in selected for u in task["source_urls"] for s in task["shops"]):
                raise ValueError("该商品在目标店铺有任务排队或执行中")
        return row, request, result, keys, pending

    def delete_verified(self, owner, identifier, selection, verify):
        with self.connection() as db:
            db.execute("BEGIN")
            snapshot = self._deletion_snapshot(db, owner, identifier, selection)
        _, request, result, keys, pending = snapshot
        targets = {}
        for key, previous in pending.items():
            if key[1] != "aliexpress_full":
                raise ValueError("该平台暂不支持删除核实")
            records = {str(i["record_id"]) for i in result.get("items", [])
                       if item_key(i) == key and i.get("record_id")}
            if previous:
                records.add(previous[0])
            listing = (request.get("listings") or {}).get(key[0], {}).get("listing") or {}
            targets[key] = records, {v["sku_code"].strip().casefold() for v in listing.get("variants", [])}
        blocked = verify(targets)
        if not isinstance(blocked, dict):
            raise ValueError("店小秘未返回核实结果")
        if blocked:
            details = "；".join(f"{u.split('/')[-1].split('.')[0]} · {name} · {reason}"
                               for (u, _, name), reason in blocked.items())
            raise ValueError(f"共 {len(targets)} 项，{len(blocked)} 项不可删除。{details}")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._deletion_snapshot(db, owner, identifier, selection) != snapshot:
                raise ValueError("核实期间记录已变化，请刷新后重试")
            if keys == pending.keys():
                db.execute("DELETE FROM jobs WHERE owner=? AND id=?", (owner, identifier))
            else:
                request.setdefault("removed", []).append(selection)
                result["items"] = [i for i in result["items"] if item_key(i) != selection]
                db.execute("UPDATE jobs SET request=?,result=? WHERE owner=? AND id=?",
                           (json.dumps(request), json.dumps(result), owner, identifier))
            db.executemany("DELETE FROM pending_records WHERE owner=? AND url=? AND platform=? AND shop=?",
                           [(owner, *key) for key in pending])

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
            db.execute("""UPDATE jobs SET state='failed',reason='preparation_failed',updated=?
                          WHERE state='queued' AND updated<? AND json_extract(request,'$.preparing')=1""",
                       (self.clock(), self.clock()-180))
            if not db.execute("SELECT enabled FROM queue_switch WHERE id=1").fetchone()[0]:
                return None
            row = db.execute("SELECT * FROM jobs WHERE state='queued' AND json_extract(request,'$.preparing') IS NULL ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET state='running',updated=? WHERE id=?", (self.clock(), row["id"]))
            return {"job_id": row["id"], "owner": row["owner"], "request": json.loads(row["request"])}
