"""Temporary selection evidence stored only in the Collector's private Redis."""

import asyncio
import base64
import json
from contextlib import contextmanager
from pathlib import Path
from subprocess import DEVNULL, Popen, TimeoutExpired
from tempfile import TemporaryDirectory

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import OutOfMemoryError, RedisError
from redis.retry import Retry

from app.plugin.infra.crawler.diagnostics import capture_page_png

from .diagnostics import DiagnosticRecorder

EVIDENCE_TTL = 24 * 60 * 60


@contextmanager
def local_redis():
    # The socket and working directory are on tmpfs, outside the backed-up data volume.
    with TemporaryDirectory(prefix="selection-redis-", dir="/dev/shm") as directory:
        socket = str(Path(directory) / "redis.sock")
        command = [
            "redis-server", "--port", "0", "--unixsocket", socket, "--unixsocketperm", "700",
            "--save", "", "--appendonly", "no", "--maxmemory", "64mb",
            "--maxmemory-policy", "noeviction",
        ]
        with Popen(command, cwd=directory, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL) as process:
            try:
                with Redis(unix_socket_path=socket, socket_connect_timeout=1, socket_timeout=2,
                           retry=Retry(NoBackoff(), 0)) as redis:
                    yield redis
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except TimeoutExpired:
                        process.kill()
                        process.wait()


def evidence_key(task_id, run_id, code):
    return f"selection:diagnostic:{task_id}:{run_id}:{code}"


class CachedDiagnosticRecorder(DiagnosticRecorder):
    def __init__(self, redis, task_id, run_id, request):
        super().__init__(None, task_id, run_id, request)
        self.redis = redis

    async def capture(self, browser, *, stage, code, message, expected_asin=None, actual_asin=None, error=None):
        record = self.new_record(stage, code, message, expected_asin, actual_asin, error, prefix="redis-")
        if record is None:
            return None
        reference, metadata = record
        image = None
        if browser is not None:
            try:
                async with asyncio.timeout(6):
                    image = base64.b64encode(await capture_page_png(browser)).decode("ascii")
            except Exception as failure:
                metadata["capture_errors"].append("screenshot_" + type(failure).__name__)
        else:
            metadata["capture_errors"].append("browser_unavailable")
        key = evidence_key(self.task_id, self.run_id, code)
        try:
            await asyncio.to_thread(self.save, key, metadata, image)
        except RedisError as failure:
            self.seen.discard((stage, code, expected_asin, actual_asin))
            print(f"临时诊断缓存不可用：{type(failure).__name__}；原采集错误保留", flush=True)
            return None
        return reference

    def save(self, key, metadata, image):
        try:
            self.redis.set(key, json.dumps({"metadata": metadata, "image": image}), ex=EVIDENCE_TTL)
        except OutOfMemoryError:
            if image is None:
                raise
            metadata["capture_errors"].append("screenshot_cache_full")
            self.redis.set(key, json.dumps({"metadata": metadata, "image": None}), ex=EVIDENCE_TTL)


def read_cached_evidence(redis, task_id, run_id):
    raw = redis.get(evidence_key(task_id, run_id, "navigation_timeout"))
    if raw is None:
        return None
    payload = json.loads(raw)
    metadata = payload["metadata"]
    return {"reference": metadata["diagnostic_ref"], "stage": metadata["stage"],
            "captured_at": metadata["captured_at"], "image": payload["image"]}
