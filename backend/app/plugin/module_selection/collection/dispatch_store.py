"""Private Collector state for batches submitted by the management service."""

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .schema import CollectionRequest
from .service import entry_url


def encode(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class DispatchError(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


class DispatchStore:
    def __init__(self, private: Path) -> None:
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = private / "dispatch.sqlite3"
        if private.is_symlink() or self.path.is_symlink():
            raise ValueError("Dispatch storage must use a private directory")
        self.path.touch(mode=0o600, exist_ok=True)
        os.chmod(self.path, 0o600)
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch (
                    run_id INTEGER PRIMARY KEY,
                    owner TEXT NOT NULL,
                    request TEXT NOT NULL,
                    state TEXT NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 0,
                    ready_at REAL NOT NULL DEFAULT 0,
                    progress TEXT,
                    result TEXT,
                    result_hash TEXT
                )
            """)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _get(db, run_id: int, owner: str):
        row = db.execute("SELECT * FROM dispatch WHERE run_id = ? AND owner = ?", (run_id, owner)).fetchone()
        if row is None:
            raise DispatchError(404, "batch_not_found")
        return row

    @staticmethod
    def _status(row) -> dict:
        progress = json.loads(row["progress"]) if row["progress"] else None
        if progress is not None:
            progress.pop("partial_result", None)
        return {
            "run_id": row["run_id"],
            "state": row["state"],
            "generation": row["generation"],
            "ready_at": row["ready_at"],
            "progress": progress,
            "result_hash": row["result_hash"],
        }

    def submit(self, owner: str, run_id: int, request: dict) -> dict:
        raw = encode(request)
        with self.transaction() as db:
            row = db.execute("SELECT * FROM dispatch WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO dispatch (run_id, owner, request, state) VALUES (?, ?, ?, 'queued')",
                    (run_id, owner, raw),
                )
                row = self._get(db, run_id, owner)
            elif row["owner"] != owner or row["request"] != raw:
                raise DispatchError(409, "batch_conflict")
            return self._status(row)

    def status(self, owner: str, run_id: int) -> dict:
        with self.transaction() as db:
            return self._status(self._get(db, run_id, owner))

    def task_id(self, owner: str, run_id: int) -> int:
        with self.transaction() as db:
            return json.loads(self._get(db, run_id, owner)["request"])["task_id"]

    def claim(self, now: float) -> dict | None:
        with self.transaction() as db:
            busy = db.execute("""
                SELECT 1 FROM dispatch
                WHERE state IN ('running', 'waiting_human', 'waiting_reopen', 'reopening',
                                'reopening_active', 'cooldown', 'complete')
                LIMIT 1
            """).fetchone()
            if busy:
                return None
            row = db.execute("""
                SELECT * FROM dispatch
                WHERE state = 'queued' AND ready_at <= ?
                ORDER BY run_id LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            generation = row["generation"] + 1
            db.execute("UPDATE dispatch SET state = 'running', generation = ? WHERE run_id = ?", (generation, row["run_id"]))
            return {
                "run_id": row["run_id"],
                "owner": row["owner"],
                "generation": generation,
                "request": json.loads(row["request"]),
                "progress": json.loads(row["progress"]) if row["progress"] else None,
            }

    def checkpoint(self, run_id: int, generation: int, state: str, progress: dict, *, ready_at: float = 0) -> None:
        transitions = {
            "running": ("running",),
            "waiting_human": ("running", "reopening_active", "waiting_human", "cooldown"),
            "cooldown": ("waiting_human", "reopening_active", "cooldown"),
            "retry_waiting": ("running",),
            "waiting_reopen": ("running", "waiting_human", "reopening_active"),
        }
        allowed = transitions[state]
        marks = ",".join("?" for _ in allowed)
        with self.transaction() as db:
            changed = db.execute(
                f"""UPDATE dispatch SET state = ?, progress = ?, ready_at = ?
                    WHERE run_id = ? AND generation = ? AND state IN ({marks})""",
                (state, encode(progress), ready_at, run_id, generation, *allowed),
            )
            if changed.rowcount != 1:
                raise DispatchError(409, "stale_batch_attempt")

    def recover(self) -> None:
        with self.transaction() as db:
            db.execute("""
                UPDATE dispatch SET state = CASE
                    WHEN state = 'running' THEN 'queued'
                    ELSE 'waiting_reopen'
                END, generation = generation + 1
                WHERE state IN ('running', 'waiting_human', 'reopening', 'reopening_active')
            """)

    def end_cooldown(self, run_id: int, generation: int, now: float) -> None:
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE dispatch SET state = 'running', ready_at = 0
                WHERE run_id = ? AND generation = ? AND state = 'cooldown' AND ready_at <= ?
            """, (run_id, generation, now))
            if changed.rowcount != 1:
                raise DispatchError(409, "cooldown_not_finished")

    def request_reopen(self, owner: str, run_id: int) -> dict:
        with self.transaction() as db:
            row = self._get(db, run_id, owner)
            if row["state"] == "retry_waiting":
                progress = json.loads(row["progress"] or "{}")
                if progress.get("retry_reason") != "navigation_timeout":
                    raise DispatchError(409, "batch_not_waiting_for_verification")
                if db.execute("""SELECT 1 FROM dispatch WHERE run_id != ?
                    AND state IN ('running', 'waiting_human', 'waiting_reopen', 'reopening',
                                  'reopening_active', 'cooldown', 'complete') LIMIT 1""", (run_id,)).fetchone():
                    raise DispatchError(409, "collector_busy")
                request = CollectionRequest.model_validate(json.loads(row["request"])["request"])
                progress["verification"] = {"code": "navigation_timeout", "url": entry_url(request), "retry_after": 0}
                progress["verification_episode"] = progress.get("verification_episode", 0) + 1
                db.execute("UPDATE dispatch SET state = 'reopening', progress = ? WHERE run_id = ?",
                           (encode(progress), run_id))
                row = self._get(db, run_id, owner)
            elif row["state"] == "waiting_reopen":
                db.execute("UPDATE dispatch SET state = 'reopening' WHERE run_id = ?", (run_id,))
                row = self._get(db, run_id, owner)
            elif row["state"] not in ("reopening", "reopening_active", "waiting_human"):
                raise DispatchError(409, "batch_not_waiting_for_verification")
            return self._status(row)

    def retry(self, owner: str, run_id: int, generation: int, now: float) -> dict:
        with self.transaction() as db:
            row = self._get(db, run_id, owner)
            if row["state"] == "retry_waiting" and row["generation"] == generation:
                if now < row["ready_at"]:
                    raise DispatchError(409, "batch_retry_not_due")
                db.execute("UPDATE dispatch SET state = 'queued' WHERE run_id = ?", (run_id,))
                row = self._get(db, run_id, owner)
            return self._status(row)

    def cancel(self, owner: str, run_id: int) -> dict:
        with self.transaction() as db:
            self._get(db, run_id, owner)
            db.execute("""
                UPDATE dispatch SET state = 'cancelled', generation = generation + 1
                WHERE run_id = ? AND state NOT IN ('cancelled', 'acknowledged')
            """, (run_id,))
            return self._status(self._get(db, run_id, owner))

    def resume(self, now: float) -> dict | None:
        with self.transaction() as db:
            row = db.execute("""
                SELECT * FROM dispatch
                WHERE state = 'reopening' OR (state = 'cooldown' AND ready_at <= ?)
                LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            generation = row["generation"] + 1
            state = "reopening_active" if row["state"] == "reopening" else "running"
            progress = json.loads(row["progress"])
            if row["state"] == "cooldown":
                progress.pop("verification", None)
            db.execute(
                "UPDATE dispatch SET generation = ?, state = ?, progress = ? WHERE run_id = ?",
                (generation, state, encode(progress), row["run_id"]),
            )
            return {
                "run_id": row["run_id"],
                "owner": row["owner"],
                "generation": generation,
                "state": row["state"],
                "request": json.loads(row["request"]),
                "progress": progress,
            }

    def finish(self, run_id: int, generation: int, result: dict) -> None:
        raw = encode(result)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE dispatch SET state = 'complete', result = ?, result_hash = ?, progress = NULL, ready_at = 0
                WHERE run_id = ? AND generation = ? AND state = 'running'
            """, (raw, digest, run_id, generation))
            if changed.rowcount != 1:
                raise DispatchError(409, "stale_batch_attempt")

    def result(self, owner: str, run_id: int) -> dict:
        with self.transaction() as db:
            row = self._get(db, run_id, owner)
            if row["state"] != "complete":
                raise DispatchError(409, "batch_result_unavailable")
            return {"result": json.loads(row["result"]), "result_hash": row["result_hash"]}

    def acknowledge(self, owner: str, run_id: int, digest: str) -> dict:
        with self.transaction() as db:
            row = self._get(db, run_id, owner)
            if row["state"] not in ("complete", "acknowledged") or digest != row["result_hash"]:
                raise DispatchError(409, "batch_result_conflict")
            if row["state"] == "complete":
                db.execute("UPDATE dispatch SET state = 'acknowledged', result = NULL WHERE run_id = ?", (run_id,))
                row = self._get(db, run_id, owner)
            return self._status(row)
