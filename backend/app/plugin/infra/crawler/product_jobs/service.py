import asyncio
import os
import signal
import threading
import time
import logging
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

from ..state import write_private_json
from ..traffic import TrafficGate
from .ali1688 import CollectionFailure, collect
from .api import handler
from .store import JobStore
from .capture_batches import CaptureBatches
from .schema import JobError
from .lifecycle import clean_files
from .dianxiaomi_queue import ClaimQueue


SHOP_CATALOG_TIMEOUT_SECONDS = 25


class JobRunner:
    def __init__(self, store, adapter, *, gate=None, timeout=120, results_dir=None, diagnostics_dir=None, batches=None):
        self.batches = batches
        self.store, self.adapter, self.gate, self.timeout = store, adapter, gate, timeout
        self.results_dir = Path(results_dir) if results_dir else None
        self.diagnostics_dir = Path(diagnostics_dir) if diagnostics_dir else None
        self.last_maintenance = 0

    def finish(self, identifier, state, **kwargs):
        if self.batches:
            kwargs["batches"] = self.batches
        self.store.finish(identifier,state,**kwargs)

    async def run_once(self):
        if time.monotonic() - self.last_maintenance >= 60:
            self.store.maintain()
            clean_files(self.store, self.results_dir, self.diagnostics_dir)
            self.last_maintenance = time.monotonic()
        if self.gate and self.gate.remaining > 0:
            return False
        job = self.store.claim(self.batches) if self.batches else self.store.claim()
        if not job:
            return False
        identifier=job['job_id']
        archive = os.getenv("COLLECTOR_PRODUCT_ASSETS")
        if archive and isinstance(self.store, ClaimQueue):
            from .assets import archive_batch

            await asyncio.to_thread(archive_batch, Path(archive), job["request"])
        try:
            if self.gate:await self.gate.navigate()
            timeout = self.timeout(job["request"]) if callable(self.timeout) else self.timeout
            if job["request"].get("shop_discovery"):
                timeout = 1800
                if self.batches:
                    job["request"]["shop_progress"] = partial(self.batches.discovery_progress,identifier)
            result=await asyncio.wait_for(self.adapter(job['request'],identifier),timeout=timeout)
            self.finish(identifier,'succeeded',result=result)
            if self.results_dir:
                try:
                    result = self.store.get(job['owner'], identifier, result=True)
                    write_private_json(self.results_dir/(identifier+'.json'),result)
                except Exception:
                    # SQLite remains the source of truth if optional export fails.
                    logging.getLogger(__name__).warning('Optional result export unavailable for job %s', identifier)
        except CollectionFailure as error:
            self.finish(identifier,error.state,reason=error.reason,diagnostic=error.diagnostic)
            if isinstance(self.store, ClaimQueue) and error.state in {"needs_login", "needs_verification"}:
                self.store.set_enabled(False)
        except asyncio.TimeoutError:
            self.finish(identifier,'failed',reason='timeout')
        except asyncio.CancelledError:
            self.finish(identifier,'failed',reason='process_interrupted')
            raise
        except Exception:
            self.finish(identifier,'failed',reason='internal_error')
        clean_files(self.store, self.results_dir, self.diagnostics_dir)
        return True

    async def serve(self):
        while True:
            if not await self.run_once():await asyncio.sleep(0.5)


class ClaimShopCatalog:
    def __init__(self, session_store, read):
        self.session_store = session_store
        self.read = read
        self.lock = asyncio.Lock()
        self.cache = None

    async def get(self):
        async with self.lock:
            record = self.session_store.load_record(discard_expired=False)
            if not record:
                return {"state": "needs_login", "shops": []}
            state, metadata = record
            version = metadata["version"]
            if self.cache and self.cache[0] == version and self.cache[1] > time.monotonic():
                return self.cache[2]
            try:
                result = {"state": "ready", **await asyncio.wait_for(self.read(state), timeout=SHOP_CATALOG_TIMEOUT_SECONDS)}
            except CollectionFailure:
                return {"state": "needs_login", "shops": []}
            except Exception:
                return {"state": "unavailable", "shops": []}
            self.cache = (version, time.monotonic() + 60, result)
            return result


async def main():
    # Execution-only state: not the RealSexyAdmin business database.
    os.umask(0o077)
    root=Path(os.environ.get('COLLECTOR_JOB_DATA','/data/private/product-jobs'))
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    import fcntl
    lock=(root/'service.lock').open('a')
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    store=JobStore(root/'jobs.sqlite3')
    store.recover()
    batches = CaptureBatches(store)
    batches.recover()
    gate=TrafficGate(root/'1688-traffic.json',interval_seconds=5)
    adapter=partial(collect,auth_dir=os.environ.get('COLLECTOR_AUTH_DIR','/auth'),
        config_path=os.environ.get('COLLECTOR_SITES','/config/sites.json'),
        diagnostics_dir=root/'diagnostics',executable=os.environ.get('COLLECTOR_CHROME','/opt/google/chrome/chrome'),gate=gate)
    registry=os.environ['COLLECTOR_CLIENT_REGISTRY']
    claim_queue = None
    claim_shops = None
    category_sync = None
    verify_delete = None
    tasks = []
    loop = asyncio.get_running_loop()
    if os.getenv("COLLECTOR_DIANXIAOMI_ENABLED") == "1":
        from .dianxiaomi_page import collect_and_claim, list_claim_shops, session_store

        claim_queue = ClaimQueue(root / "dianxiaomi.sqlite3")
        claim_queue.recover()
        auth_dir = os.environ.get("COLLECTOR_AUTH_DIR", "/auth")
        executable = os.environ.get("COLLECTOR_CHROME", "/opt/google/chrome/chrome")
        from .dianxiaomi_delete import verify
        verify_delete = partial(verify, auth_dir=auth_dir, executable=executable)
        from .category_catalog import CategorySync
        category_sync = CategorySync(session_store(auth_dir))
        catalog = ClaimShopCatalog(session_store(auth_dir), partial(list_claim_shops, executable=executable))

        def claim_shops():
            future = asyncio.run_coroutine_threadsafe(catalog.get(), loop)
            try:
                return future.result(timeout=SHOP_CATALOG_TIMEOUT_SECONDS + 2)
            except TimeoutError:
                future.cancel()
                raise JobError(503, "shop_catalog_timeout") from None

        claim_runner = JobRunner(claim_queue, partial(
            collect_and_claim, auth_dir=auth_dir, executable=executable,
            report=claim_queue.report,
        ), timeout=None)
        tasks.append(asyncio.create_task(claim_runner.serve()))
    bind_host = '127.0.0.1' if os.environ.get('COLLECTOR_WSL_HOST_NETWORK') == '1' else '0.0.0.0'
    server=ThreadingHTTPServer((bind_host,8090),handler(store,registry,claim_queue,claim_shops,category_sync,verify_delete,batches=batches));server.daemon_threads=True
    threading.Thread(target=server.serve_forever,daemon=True).start()
    runner=JobRunner(store,adapter,gate=gate,results_dir=os.environ.get('COLLECTOR_RESULT_DIR','/data/product-results'),diagnostics_dir=root/'diagnostics',batches=batches)
    tasks.append(asyncio.create_task(runner.serve()))
    stop=asyncio.Event()
    for sig in (signal.SIGINT,signal.SIGTERM):loop.add_signal_handler(sig,stop.set)
    stop_task=asyncio.create_task(stop.wait())
    try:
        done,_=await asyncio.wait([*tasks,stop_task],return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task in done:
                await task
    finally:
        for task in [*tasks, stop_task]:
            task.cancel()
        await asyncio.gather(*tasks,stop_task,return_exceptions=True)
        await asyncio.to_thread(server.shutdown);server.server_close();lock.close()


if __name__=='__main__':asyncio.run(main())
