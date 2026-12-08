"""采集端私有执行队列；业务查询和任务状态仍由后台数据库负责。"""

import contextlib
import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .schema import CollectionIssue, CollectionRequest, CollectionResult


@contextlib.contextmanager
def single_instance(directory: Path):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = directory / "worker.lock"
    with lock_path.open("a+b") as handle:
        handle.seek(0)
        handle.write(b"0")
        handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("同一数据目录已有采集端运行") from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Spool:
    def __init__(self, directory: Path, server: str, batches: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path, self.server, self.batches = directory / "queue.sqlite3", server, batches
        if directory.is_symlink() or self.path.is_symlink():
            raise ValueError("私有队列目录不接受符号链接")
        os.chmod(directory, 0o700)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS config (name TEXT PRIMARY KEY,value TEXT NOT NULL)")
            configured = db.execute("SELECT value FROM config WHERE name='batches_directory'").fetchone()
            resolved = str(batches.resolve())
            if configured is not None and configured[0] != resolved:
                raise ValueError("私有队列已绑定其他批次目录，请使用原目录或新的私有目录")
            db.execute("INSERT OR IGNORE INTO config(name,value) VALUES('batches_directory',?)", (resolved,))
            db.execute("""CREATE TABLE IF NOT EXISTS batches (
              server TEXT NOT NULL, task_id INTEGER NOT NULL, run_id INTEGER NOT NULL,
              lease_token TEXT, request TEXT NOT NULL, started_at TEXT NOT NULL,
              batch_name TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              result_hash TEXT, last_error TEXT,
              PRIMARY KEY (server, task_id, run_id))""")
        os.chmod(self.path, 0o600)

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def claim(self, job: dict) -> str:
        name = uuid4().hex + ".json"
        with self.connect() as db:
            db.execute("INSERT INTO batches(server,task_id,run_id,lease_token,request,started_at,batch_name,state) VALUES(?,?,?,?,?,?,?,'collecting')",
                       (self.server, job["task_id"], job["run_id"], job["token"], json.dumps(job["request"]), datetime.now(UTC).isoformat(), name))
        return name

    def finish(self, task_id: int, run_id: int, result_path: Path):
        digest = hashlib.sha256(result_path.read_bytes()).hexdigest()
        with self.connect() as db:
            db.execute("UPDATE batches SET state='pending',result_hash=? WHERE server=? AND task_id=? AND run_id=? AND state='collecting'",
                       (digest, self.server, task_id, run_id))

    def rows(self, state: str) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM batches WHERE server=? AND state=? ORDER BY started_at,run_id", (self.server, state))]

    def update(self, row: dict, state: str, error: str | None = None):
        with self.connect() as db:
            db.execute("UPDATE batches SET state=?,attempts=attempts+1,last_error=?,lease_token=CASE WHEN ? IN ('sent','quarantined') THEN NULL ELSE lease_token END WHERE server=? AND task_id=? AND run_id=?",
                       (state, error, state, self.server, row["task_id"], row["run_id"]))

    def recover(self):
        """已完整落盘的继续补传；进程中断无结果的登记失败，不能假装续跑浏览器。"""
        self.batches.mkdir(parents=True, exist_ok=True)
        for row in self.rows("collecting"):
            path = self.batches / row["batch_name"]
            if not path.exists():
                result = CollectionResult(
                    request=CollectionRequest.model_validate_json(row["request"]),
                    protocol_version=2, engine="crawlee", started_at=datetime.fromisoformat(row["started_at"]),
                    finished_at=datetime.now(UTC), issues=[CollectionIssue(
                        stage="worker", code="process_interrupted", message="采集进程中断，本批未完成，请人工重试任务",
                    )],
                )
                temporary = path.with_suffix(".tmp")
                temporary.write_text(result.model_dump_json(indent=2), encoding="utf-8")
                os.replace(temporary, path)
            self.finish(row["task_id"], row["run_id"], path)

    def payload(self, row: dict) -> dict:
        path = self.batches / row["batch_name"]
        if path.is_symlink() or path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("本地批次文件无效")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != row["result_hash"]:
            raise ValueError("本地批次校验失败")
        result = CollectionResult.model_validate_json(content)
        if result.request.model_dump(mode="json") != json.loads(row["request"]):
            raise ValueError("本地批次研究条件不符")
        return {"token": row["lease_token"], "result": result.model_dump(mode="json")}
