"""Durable 1688 batch state stored alongside the shared capture results."""

import hashlib
import json
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator

from .schema import JobError, JobRequest, ProductReference

DEFAULT_SETTINGS = {"detail_interval": 30, "shop_interval": 10, "retry_interval": 60, "retries": 2}


class BatchSettings(BaseModel):
    detail_interval: int = Field(default=30, ge=1, le=3600)
    shop_interval: int = Field(default=10, ge=1, le=3600)
    retry_interval: int = Field(default=60, ge=1, le=86400)
    retries: int = Field(default=2, ge=0, le=10)


class BatchSubmit(BaseModel):
    links: list[str] = Field(min_length=1, max_length=5000)
    session_name: str
    request_id: UUID
    actor_id: int
    source: str = Field(default="links", pattern="^(links|shop)$")

    @field_validator("session_name")
    @classmethod
    def session_valid(cls, value):
        return JobRequest.validate_session_name(value)


def canonical_shop(raw):
    url = urlsplit(raw.strip())
    if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.1688\.com", url.hostname or "")
            or url.hostname.split(".")[0] in {"www", "detail", "m", "login", "s", "h5"}
            or url.username or url.password or url.port not in {None, 443}
            or url.path.rstrip("/") not in {"", "/index", "/index.htm", "/index.html"}):
        raise ValueError("请输入 1688 店铺首页 HTTPS 链接")
    return f"https://{url.hostname}/"


class CaptureBatches:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS capture_settings (
                    owner TEXT PRIMARY KEY, settings TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    next_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS capture_batches (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
                    session_name TEXT NOT NULL, actor_id INTEGER NOT NULL, source TEXT NOT NULL,
                    created REAL NOT NULL, state TEXT NOT NULL DEFAULT 'enabled'
                );
                CREATE INDEX IF NOT EXISTS capture_batches_owner ON capture_batches(owner,created);
                CREATE TABLE IF NOT EXISTS capture_batch_items (
                    id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, owner TEXT NOT NULL,
                    url TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    ready_at REAL NOT NULL DEFAULT 0, job_id TEXT, reason TEXT,
                    updated REAL NOT NULL, UNIQUE(batch_id,url)
                );
                CREATE TABLE IF NOT EXISTS capture_discovery_progress (
                    job_id TEXT PRIMARY KEY,pages INTEGER NOT NULL,products INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS capture_imports (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL, actor_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS capture_import_items (
                    import_id TEXT NOT NULL, item_id INTEGER NOT NULL, version INTEGER NOT NULL,
                    source_job_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                    reason TEXT, lease_until REAL NOT NULL DEFAULT 0, lease_token TEXT,
                    PRIMARY KEY(import_id,item_id)
                );
                CREATE TABLE IF NOT EXISTS capture_review_events (
                    id TEXT PRIMARY KEY,owner TEXT NOT NULL,message TEXT NOT NULL,created REAL NOT NULL,
                    lease_until REAL NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS capture_reviews (
                    owner TEXT NOT NULL, url TEXT NOT NULL, version INTEGER NOT NULL,
                    patch TEXT NOT NULL, actor_id INTEGER NOT NULL, PRIMARY KEY(owner,url)
                );
                CREATE INDEX IF NOT EXISTS capture_batch_items_owner_url ON capture_batch_items(owner,url);
            """)

    def settings(self, owner, data=None):
        with self.store.connection() as db:
            if data is not None:
                db.execute("""INSERT INTO capture_settings(owner,settings) VALUES (?,?)
                           ON CONFLICT(owner) DO UPDATE SET settings=excluded.settings""", (owner, data.model_dump_json()))
            return self.read_settings(db, owner)

    @staticmethod
    def read_settings(db, owner):
        row = db.execute("SELECT settings,enabled,next_at FROM capture_settings WHERE owner=?", (owner,)).fetchone()
        return {**DEFAULT_SETTINGS, **(json.loads(row["settings"]) if row else {}),
                "enabled": bool(row["enabled"]) if row else True, "next_at": row["next_at"] if row else 0}

    def inspect(self, owner, links):
        states = {}
        with self.store.connection() as db:
            for raw in links:
                url = ProductReference(platform="1688",url=raw).url
                item = db.execute("""SELECT state FROM capture_batch_items WHERE owner=? AND url=?
                    AND state IN ('queued','running','ready','ignored','importing') ORDER BY id DESC LIMIT 1""",
                    (owner,url)).fetchone()
                if item:
                    states[url] = item["state"]
                    continue
                single = db.execute("""SELECT 1 FROM jobs WHERE owner=? AND state IN ('queued','running')
                    AND json_extract(request,'$.url')=? LIMIT 1""", (owner,url)).fetchone()
                current = self.store._current_row(db,owner,{"platform":"1688","url":url})
                states[url] = "queued" if single else ("reuse" if current else "new")
        return states

    def submit(self, owner, request):
        urls = list(dict.fromkeys(ProductReference(platform="1688", url=url).url for url in request.links))
        now = self.store.clock()
        created = []
        skipped = 0
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            request_id = str(request.request_id)
            prior = db.execute("SELECT id FROM capture_batches WHERE owner=? AND request_id=? ORDER BY rowid", (owner, request_id)).fetchall()
            if prior:
                return {"batches": [row["id"] for row in prior], "replayed": True, "skipped": 0}
            eligible = []
            for url in urls:
                existing = db.execute("""SELECT 1 FROM capture_batch_items
                    WHERE owner=? AND url=? AND state IN ('queued','running','ready','ignored','importing') LIMIT 1""",
                    (owner, url)).fetchone()
                single = db.execute("""SELECT 1 FROM jobs WHERE owner=? AND state IN ('queued','running')
                    AND json_extract(request,'$.url')=? LIMIT 1""", (owner, url)).fetchone()
                if existing or single:
                    skipped += 1
                    continue
                current = self.store._current_row(db, owner, {"platform": "1688", "url": url})
                eligible.append((url, "ready" if current else "queued"))
            for offset in range(0, len(eligible), 500):
                batch_id = uuid4().hex
                db.execute("""INSERT INTO capture_batches(id,owner,request_id,session_name,actor_id,source,created)
                           VALUES (?,?,?,?,?,?,?)""",
                           (batch_id, owner, request_id, request.session_name, request.actor_id, request.source, now))
                db.executemany("""INSERT INTO capture_batch_items(batch_id,owner,url,state,updated) VALUES (?,?,?,?,?)""",
                               [(batch_id, owner, url, state, now) for url, state in eligible[offset:offset + 500]])
                created.append(batch_id)
                group = eligible[offset:offset + 500]
                if all(state == "ready" for _, state in group):
                    self.notice(db,owner,"batch-"+batch_id,f"1688 批次完成。成功复用 {len(group)} 件本地采集结果。")
        return {"batches": created, "replayed": False, "skipped": skipped}

    def discover(self, owner, url, session_name, request_id):
        request = {
            "platform": "1688", "url": canonical_shop(url),
            "session_name": JobRequest.validate_session_name(session_name),
            "save_mode": "overwrite", "shop_discovery": True,
            "shop_interval": self.settings(owner)["shop_interval"],
        }
        key = str(UUID(request_id))
        with self.store.connection() as db:
            previous = db.execute("SELECT * FROM jobs WHERE owner=? AND idem=?", (owner,key)).fetchone()
            if previous:
                old = json.loads(previous["request"])
                if old.get("url") != request["url"] or old.get("session_name") != session_name or not old.get("shop_discovery"):
                    raise JobError(409,"idempotency_conflict")
                return {**self.store.metadata(previous,db=db),"replayed":True}
        job, replayed = self.store.submit(owner, key, request)
        return {**job, "replayed": replayed}

    def discovery_progress(self, identifier, pages, products):
        with self.store.connection() as db:
            db.execute("INSERT OR REPLACE INTO capture_discovery_progress VALUES (?,?,?)",
                       (identifier,pages,products))

    def discovery_status(self, owner, identifier):
        job = self.store.get(owner,identifier,include_result=True)
        if not job.get("shop_discovery"):
            raise JobError(404,"shop_discovery_not_found")
        with self.store.connection() as db:
            progress = db.execute("SELECT pages,products FROM capture_discovery_progress WHERE job_id=?",(identifier,)).fetchone()
            return {**job,"progress":dict(progress) if progress else None}

    def overview(self, owner):
        with self.store.connection() as db:
            rows = db.execute("""SELECT b.*, COUNT(i.id) AS total,
                SUM(i.state='queued') AS queued, SUM(i.state='running') AS running,
                SUM(i.state='failed') AS failed, SUM(i.state IN ('ready','ignored','importing','stored')) AS succeeded
                FROM capture_batches b JOIN capture_batch_items i ON b.id=i.batch_id
                WHERE b.owner=? GROUP BY b.id ORDER BY b.created DESC,b.rowid DESC LIMIT 100""", (owner,)).fetchall()
            return {"settings": self.read_settings(db, owner), "batches": [dict(row) for row in rows]}

    def items(self, owner, batch_id, page, size):
        with self.store.connection() as db:
            total = db.execute("SELECT COUNT(*) FROM capture_batch_items WHERE owner=? AND batch_id=?", (owner, batch_id)).fetchone()[0]
            rows = db.execute("""SELECT id,url,state,attempts,reason,updated FROM capture_batch_items
                WHERE owner=? AND batch_id=? ORDER BY id LIMIT ? OFFSET ?""", (owner, batch_id, size, (page - 1) * size)).fetchall()
            return {"total": total, "rows": [dict(row) for row in rows]}

    @staticmethod
    def review_row(db, owner, item_id):
        row = db.execute("""SELECT i.*,COALESCE(r.version,0) AS version,COALESCE(r.patch,'{}') AS patch
            FROM capture_batch_items i LEFT JOIN capture_reviews r ON r.owner=i.owner AND r.url=i.url
            WHERE i.owner=? AND i.id=?""", (owner,item_id)).fetchone()
        if not row:
            raise JobError(404, "review_not_found")
        return row

    def review(self, owner, item_id):
        with self.store.connection() as db:
            row = self.review_row(db, owner, item_id)
            current = self.store._current_row(db, owner, {"platform":"1688","url":row["url"]})
            return {**dict(row), "patch": json.loads(row["patch"]), "result": json.loads(current["result"]) if current else None,
                    "source_job_id": current["id"] if current else None}

    def reviews(self, owner, state, batch, keyword, page, size):
        if state not in {"ready","ignored","stored","importing"}:
            raise JobError(422, "invalid_review_state")
        # Only project the fields used in the list. Full snapshots are loaded per item.
        sql = """FROM capture_batch_items i
            LEFT JOIN capture_reviews r ON r.owner=i.owner AND r.url=i.url
            LEFT JOIN current_products c ON c.scope='[' || json_quote(i.owner) || ', "1688", ' || json_quote(i.url) || ']'
            LEFT JOIN jobs j ON j.id=c.job_id
            WHERE i.owner=? AND i.state=?
              AND (? IS NULL OR i.batch_id=?)
              AND (?='' OR instr(lower(COALESCE(json_extract(r.patch,'$.title'),json_extract(j.result,'$.title'),'')),lower(?))>0
                       OR instr(i.url,?)>0)"""
        args = (owner,state,batch,batch,keyword,keyword,keyword)
        with self.store.connection() as db:
            total = db.execute("SELECT count(*) " + sql,args).fetchone()[0]
            rows = db.execute("""SELECT i.id,i.url,i.batch_id,i.reason,i.state,i.updated,
                COALESCE(r.version,0) AS version,json_extract(r.patch,'$.category_code') AS category_code,
                COALESCE(json_extract(r.patch,'$.title'),json_extract(j.result,'$.title')) AS title,
                json_extract(j.result,'$.images[0]') AS image,
                json_extract(j.result,'$.weight_raw') AS weight,
                json_extract(j.result,'$.price_range.min') AS price,
                json_array_length(j.result,'$.sku.variants') AS sku_count """
                + sql + " ORDER BY COALESCE(json_extract(j.result,'$.collected_at'),i.updated) DESC,i.id DESC LIMIT ? OFFSET ?",
                (*args,size,(page-1)*size)).fetchall()
            return {"total":total,"rows":[dict(row) for row in rows]}

    def change_review(self, owner, item_id, version, actor_id, patch=None, action=None):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.review_row(db,owner,item_id)
            if row["version"] != version:
                raise JobError(409,"review_version_changed")
            if action == "restore" and row["state"] == "ignored":
                batch = db.execute("SELECT id FROM capture_batches WHERE id=?", (row["batch_id"],)).fetchone()
                if not batch:
                    batch_id = uuid4().hex
                    db.execute("""INSERT INTO capture_batches(id,owner,request_id,session_name,actor_id,source,created)
                        VALUES (?,?,?,?,?,'links',?)""",
                        (batch_id,owner,batch_id,"default-1688",actor_id,self.store.clock()))
                    db.execute("UPDATE capture_batch_items SET batch_id=? WHERE id=?", (batch_id,item_id))
                state = "ready"
            elif row["state"] == "ready":
                state = {"ignore":"ignored", "import":"importing", None:"ready"}[action]
            else:
                raise JobError(409,"review_state_changed")
            document = json.loads(row["patch"])
            if patch is not None:
                document.update(patch)
            db.execute("""INSERT INTO capture_reviews VALUES (?,?,?,?,?) ON CONFLICT(owner,url) DO UPDATE SET
                version=excluded.version,patch=excluded.patch,actor_id=excluded.actor_id""",
                (owner,row["url"],version+1,json.dumps(document,ensure_ascii=False),actor_id))
            db.execute("UPDATE capture_batch_items SET state=?,reason=NULL,updated=? WHERE id=?",
                       (state,self.store.clock(),item_id))
            return {"version":version+1,"state":state}

    def enqueue_import(self, owner, import_id, actor_id, items):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT owner FROM capture_imports WHERE id=?", (import_id,)).fetchone()
            if prior:
                if prior["owner"] != owner:
                    raise JobError(404,"import_not_found")
                return
            db.execute("INSERT INTO capture_imports VALUES (?,?,?,?)",(import_id,owner,self.store.clock(),actor_id))
            for item in items:
                row = self.review_row(db,owner,item["id"])
                current = self.store._current_row(db,owner,{"platform":"1688","url":row["url"]})
                # Keep the batch transaction atomic when a preview changed.
                if row["state"] != "ready" or row["version"] != item["version"] or not current or current["id"] != item["source_job_id"]:
                    raise JobError(409,"review_version_changed")
                db.execute("INSERT INTO capture_import_items(import_id,item_id,version,source_job_id) VALUES (?,?,?,?)",
                           (import_id,row["id"],row["version"],current["id"]))
                db.execute("UPDATE capture_batch_items SET state='importing',reason=NULL WHERE id=?",(row["id"],))

    def imports(self, owner):
        with self.store.connection() as db:
            rows = db.execute("""SELECT t.id,t.created,COUNT(*) AS total,
                SUM(i.state='succeeded') AS succeeded,SUM(i.state='failed') AS failed,
                SUM(i.state='skipped') AS skipped,SUM(i.state IN ('queued','running')) AS remaining
                FROM capture_imports t JOIN capture_import_items i ON i.import_id=t.id
                WHERE t.owner=? GROUP BY t.id ORDER BY t.created DESC LIMIT 20""",(owner,)).fetchall()
            return [dict(row) for row in rows]

    def claim_import(self, owner):
        now = self.store.clock()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT i.* FROM capture_import_items i JOIN capture_imports t ON t.id=i.import_id
                WHERE t.owner=? AND (i.state='queued' OR (i.state='running' AND i.lease_until<?))
                ORDER BY t.created,i.item_id LIMIT 1""",(owner,now)).fetchone()
            if not row:
                return None
            token = uuid4().hex
            db.execute("""UPDATE capture_import_items SET state='running',lease_until=?,lease_token=?
                WHERE import_id=? AND item_id=?""",(now+300,token,row["import_id"],row["item_id"]))
            return {**dict(row),"lease_token":token}

    def import_result(self, owner, payload):
        state = payload["state"]
        if state not in {"succeeded","skipped","failed"}:
            raise JobError(422,"invalid_review_state")
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.review_row(db,owner,payload["item_id"])
            changed = db.execute("""UPDATE capture_import_items SET state=?, reason=?, lease_token=NULL
                WHERE import_id=? AND item_id=? AND state='running' AND lease_token=?
                AND EXISTS (SELECT 1 FROM capture_imports WHERE id=? AND owner=?)""",
                (state,payload.get("reason"),payload["import_id"],row["id"],payload["lease_token"],payload["import_id"],owner)).rowcount
            if not changed:
                raise JobError(409,"review_state_changed")
            outcome = "ready" if state == "failed" else "stored"
            db.execute("UPDATE capture_batch_items SET state=?,reason=?,updated=? WHERE id=?",
                       (outcome,payload.get("reason"),self.store.clock(),row["id"]))
            if outcome == "stored":
                db.execute("DELETE FROM capture_reviews WHERE owner=? AND url=?", (owner,row["url"]))

    def notice(self, db, owner, key, message):
        db.execute("INSERT OR IGNORE INTO capture_review_events(id,owner,message,created) VALUES (?,?,?,?)",
                   (key,owner,message,self.store.clock()))

    def claim_notice(self, owner):
        now = self.store.clock()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute("""SELECT id,message FROM capture_review_events WHERE owner=? AND delivered=0
                AND lease_until<=? ORDER BY created LIMIT 1""",(owner,now)).fetchone()
            if event:
                db.execute("UPDATE capture_review_events SET lease_until=? WHERE id=?",(now+120,event["id"]))
            return dict(event) if event else None

    def acknowledge_notice(self, owner, identifier):
        with self.store.connection() as db:
            db.execute("UPDATE capture_review_events SET delivered=1 WHERE id=? AND owner=?",(identifier,owner))

    def control(self, owner, action, batch_id=None, item_id=None):
        now = self.store.clock()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if action in {"enable", "disable"}:
                db.execute("""INSERT INTO capture_settings(owner,settings,enabled) VALUES (?,?,?)
                           ON CONFLICT(owner) DO UPDATE SET enabled=excluded.enabled""",
                           (owner, json.dumps(DEFAULT_SETTINGS), int(action == "enable")))
                return
            batch = db.execute("SELECT * FROM capture_batches WHERE id=? AND owner=?", (batch_id, owner)).fetchone()
            if not batch:
                raise JobError(404, "batch_not_found")
            if action == "delete":
                busy = db.execute("""SELECT 1 FROM capture_batch_items WHERE batch_id=?
                    AND state IN ('queued','running','importing')""", (batch_id,)).fetchone()
                if busy:
                    raise JobError(409, "batch_busy")
                db.execute("DELETE FROM capture_batch_items WHERE batch_id=? AND state!='ignored'", (batch_id,))
                db.execute("DELETE FROM capture_batches WHERE id=?", (batch_id,))
            elif action in {"pause", "resume", "cancel"}:
                if batch["state"] == "cancelled":
                    raise JobError(409, "batch_cancelled")
                state = {"pause": "paused", "resume": "enabled", "cancel": "cancelled"}[action]
                db.execute("UPDATE capture_batches SET state=? WHERE id=?", (state, batch_id))
                if action == "cancel":
                    db.execute("UPDATE capture_batch_items SET state='cancelled',updated=? WHERE batch_id=? AND state='queued'", (now, batch_id))
            elif action == "retry":
                if batch["state"] == "cancelled":
                    raise JobError(409, "batch_cancelled")
                db.execute("""UPDATE capture_batch_items AS item SET state='queued',attempts=0,ready_at=0,
                    job_id=NULL,reason=NULL,updated=? WHERE batch_id=? AND state='failed' AND (? IS NULL OR id=?)
                    AND NOT EXISTS (SELECT 1 FROM capture_batch_items other WHERE other.owner=item.owner
                    AND other.url=item.url AND other.id!=item.id
                    AND other.state IN ('queued','running','ready','ignored','importing','stored'))""", (now, batch_id, item_id, item_id))
            else:
                raise JobError(422, "invalid_batch_action")

    def claim(self, db):
        now = self.store.clock()
        row = db.execute("""SELECT i.*,b.session_name FROM capture_batch_items i
            JOIN capture_batches b ON b.id=i.batch_id LEFT JOIN capture_settings s ON s.owner=i.owner
            WHERE b.state='enabled' AND i.state='queued' AND i.ready_at<=?
              AND COALESCE(s.enabled,1)=1 AND COALESCE(s.next_at,0)<=?
              AND NOT EXISTS (SELECT 1 FROM capture_batches blocked WHERE blocked.owner=b.owner
              AND blocked.session_name=b.session_name AND blocked.state='session_paused')
            ORDER BY b.created,b.rowid,i.ready_at,i.id LIMIT 1""", (now, now)).fetchone()
        if row is None:
            return None
        request = {"platform":"1688","url":row["url"],"session_name":row["session_name"],"save_mode":"overwrite"}
        current = self.store._current_row(db, row["owner"], request)
        if current:
            db.execute("UPDATE capture_batch_items SET state='ready',updated=? WHERE id=?", (now,row["id"]))
            return None
        identifier = uuid4().hex
        payload = json.dumps(request, ensure_ascii=False)
        db.execute("""INSERT INTO jobs(id,owner,idem,fingerprint,request,state,created,updated)
            VALUES (?,?,?,?,?,'running',?,?)""",
            (identifier,row["owner"],identifier,hashlib.sha256(payload.encode()).hexdigest(),payload,now,now))
        db.execute("""UPDATE capture_batch_items SET state='running',job_id=?,attempts=attempts+1,updated=?
            WHERE id=?""", (identifier,now,row["id"]))
        return {"job_id": identifier, "request": request, "owner": row["owner"]}

    def finish(self, db, identifier, state, reason):
        row = db.execute("""SELECT i.*,b.state AS batch_state FROM capture_batch_items i
            JOIN capture_batches b ON b.id=i.batch_id WHERE i.job_id=? AND i.state='running'""", (identifier,)).fetchone()
        if not row:
            job = db.execute("SELECT owner,request FROM jobs WHERE id=?", (identifier,)).fetchone()
            if job and json.loads(job["request"]).get("shop_discovery"):
                if state == "succeeded":
                    self.notice(db,job["owner"],identifier,"1688 整店链接获取完成，请查看采集清单。")
                elif state == "needs_verification":
                    self.notice(db,job["owner"],identifier,"1688 整店采集遇到验证码，请检查会话。")
            return
        now = self.store.clock()
        settings = self.read_settings(db,row["owner"])
        db.execute("""INSERT INTO capture_settings(owner,settings,next_at) VALUES (?,?,?)
                   ON CONFLICT(owner) DO UPDATE SET next_at=excluded.next_at""",
                   (row["owner"], json.dumps(DEFAULT_SETTINGS), now + settings["detail_interval"]))
        ready_at = now
        attempts = row["attempts"]
        if state == "succeeded":
            outcome = "ready"
        elif row["batch_state"] == "cancelled":
            outcome = "cancelled"
        elif state in {"needs_login","needs_verification"}:
            outcome = "queued"
            attempts -= 1
            db.execute("UPDATE capture_batches SET state='session_paused' WHERE id=?", (row["batch_id"],))
        elif reason == "process_interrupted":
            outcome = "queued"
            attempts -= 1
        elif attempts <= settings["retries"]:
            outcome = "queued"
            ready_at = now + settings["retry_interval"]
        else:
            outcome = "failed"
        db.execute("""UPDATE capture_batch_items SET state=?,reason=?,ready_at=?,updated=?,attempts=?
            WHERE id=?""", (outcome,reason,ready_at,now,attempts,row["id"]))

        if state == "needs_verification":
            self.notice(db,row["owner"],identifier,"1688 批量采集遇到验证码，已暂停该会话。")
        elif reason == "process_interrupted":
            self.notice(db,row["owner"],identifier,"1688 采集服务中断，未完成商品已保留。")
        counts = db.execute("""SELECT SUM(state IN ('queued','running')) AS pending,
            SUM(state IN ('ready','ignored','importing','stored')) AS succeeded,
            SUM(state='failed') AS failed,SUM(state='cancelled') AS skipped
            FROM capture_batch_items WHERE batch_id=?""",(row["batch_id"],)).fetchone()
        if not counts["pending"] and row["batch_state"] != "cancelled":
            self.notice(db,row["owner"],"batch-"+row["batch_id"],
                        f"1688 批次完成。成功 {counts['succeeded']} 件，失败 {counts['failed']} 件，跳过 {counts['skipped']} 件。")

    def recover(self):
        with self.store.connection() as db:
            db.execute("""UPDATE jobs SET state='queued',reason=NULL WHERE state='failed'
                AND reason='process_interrupted' AND json_extract(request,'$.shop_discovery')=1""")
            db.execute("DELETE FROM capture_discovery_progress WHERE job_id NOT IN (SELECT id FROM jobs)")
            interrupted = db.execute("SELECT DISTINCT owner,batch_id,job_id FROM capture_batch_items WHERE state='running'").fetchall()
            for row in interrupted:
                self.notice(db,row["owner"],"restart-"+row["job_id"],"1688 采集服务已恢复，未完成的商品继续排队。")
            db.execute("""UPDATE capture_batch_items
                SET state=CASE WHEN batch_id IN (SELECT id FROM capture_batches WHERE state='cancelled')
                               THEN 'cancelled' ELSE 'queued' END,
                    attempts=MAX(0,attempts-1),job_id=NULL WHERE state='running'""")
