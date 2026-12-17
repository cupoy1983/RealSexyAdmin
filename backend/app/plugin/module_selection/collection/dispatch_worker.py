"""Run the inbound selection API and its serial browser executor together."""

import argparse
import asyncio
import os
import shutil
import ssl
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from app.plugin.infra.crawler.session import GuestSessionStore
from app.plugin.infra.crawler.traffic import TrafficGate

from .assistance import HumanAssistance
from .diagnostic_cache import CachedDiagnosticRecorder, local_redis
from .diagnostics import CURRENT_DIAGNOSTICS
from .dispatch_api import handler
from .dispatch_assistance import DispatchAssistance
from .dispatch_progress import DispatchProgress
from .dispatch_store import DispatchError, DispatchStore
from .runtime import CURRENT_ASSISTANCE, CURRENT_CHECKPOINT, CURRENT_GATE, CURRENT_SESSION, NAVIGATION_COOLDOWN_SECONDS, cooldown_result
from .schema import CollectionRequest
from .service import entry_url
from .spool import single_instance
from .worker import execute, save_result


HUMAN_CODES = {
    "captcha", "human_verification", "access_denied", "age_verification", "login_required",
    "delivery_unverified", "delivery_changed", "currency_unverified", "http_401", "http_403", "http_429",
}


class BrowserExecutor:
    def __init__(self, store, private, output, diagnostic, browser=None):
        self.store, self.private, self.output, self.diagnostic, self.browser = store, private, output, diagnostic, browser
        self.gate = TrafficGate(private / "traffic.json")
        self.local = None

    async def control(self, owner, run_id, action, window, data):
        local = self.local
        if local is None or local.progress.batch["run_id"] != run_id:
            raise DispatchError(409, "no_live_browser")
        if action in {"desktop", "resume"}:
            return local.set_command(owner, action, window)
        return await local.viewer(owner, window, action, data)

    async def collect(self, job):
        request = CollectionRequest.model_validate(job["request"]["request"])
        task_id, run_id = job["request"]["task_id"], job["run_id"]
        progress = DispatchProgress(self.store, job, request)
        self.local = local = DispatchAssistance(progress)
        path = f"{task_id}/runs/{run_id}"
        tokens = {
            CURRENT_CHECKPOINT: progress,
            CURRENT_GATE: self.gate,
            CURRENT_SESSION: GuestSessionStore(self.private / "guest-session.json", f"amazon:US:en-US:{request.postal_code}",
                                              {"amazon.com", "www.amazon.com"}),
            CURRENT_DIAGNOSTICS: CachedDiagnosticRecorder(self.diagnostic, task_id, run_id, request),
            CURRENT_ASSISTANCE: HumanAssistance(local, path, ""),
        }
        markers = [(variable, variable.set(value)) for variable, value in tokens.items()]
        try:
            await self.attempt(job, progress, request)
        finally:
            for variable, marker in reversed(markers):
                variable.reset(marker)
            self.local = None

    async def attempt(self, job, progress, request):
        for attempt in range(2):
            assistance = CURRENT_ASSISTANCE.get()
            result = await execute(request, self.browser)
            result.assistance_requested = assistance.used
            result.assistance_resolved = assistance.resolved
            result.assistance_outcome = assistance.outcome if assistance.used else None
            if assistance.retry_reason:
                result.retry_reason = assistance.retry_reason
            if result.status == "completed":
                save_result(self.output, result, f"dispatch-{job['run_id']}.json")
                self.store.finish(job["run_id"], job["generation"], result.model_dump(mode="json"))
                cooldown_result(self.gate, result)
                return
            restricted = next((issue for issue in result.issues if issue.code in HUMAN_CODES or (
                issue.code.startswith("http_") and issue.retry_after_seconds is not None
            )), None)
            if restricted or progress.data.get("verification"):
                if not progress.data.get("verification"):
                    progress.data["verification"] = {"code": restricted.code,
                                                     "url": progress.data.pop("blocked_url", None) or entry_url(request),
                                                     "retry_after": restricted.retry_after_seconds or 0}
                    progress.data["verification_episode"] = progress.data.get("verification_episode", 0) + 1
                if progress.state != "cooldown":
                    progress.update("waiting_reopen")
                return
            issue = result.issues[-1] if result.issues else None
            reason = result.retry_reason or (issue.code if issue else "collection_failed")
            progress.data["retry_reason"] = reason
            progress.data["failure_stage"] = issue.stage if issue else None
            if issue and issue.diagnostic_ref:
                progress.data["diagnostic_ref"] = issue.diagnostic_ref
            reference = progress.data.get("diagnostic_ref") or "未留档"
            print(f"{job['run_id']}：{reason}，诊断编号 {reference}。", flush=True)
            due = time.time() + max(NAVIGATION_COOLDOWN_SECONDS, self.gate.remaining)
            if attempt == 0 and not progress.data.get("first_retry_due"):
                progress.data["first_retry_due"] = due
                progress.update("running", ready_at=due)
                await asyncio.sleep(max(0, due - time.time()))
                continue
            progress.data.pop("first_retry_due", None)
            progress.update("retry_waiting", ready_at=due)
            return

    async def run(self):
        self.store.recover()
        while True:
            job = self.store.resume(time.time()) or self.store.claim(time.time())
            if job is None:
                await asyncio.sleep(1)
                continue
            task = asyncio.create_task(self.collect(job))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=1)
                    if self.store.status(job["owner"], job["run_id"])["state"] == "cancelled":
                        task.cancel()
                await asyncio.gather(task, return_exceptions=False)
            except (DispatchError, asyncio.CancelledError):
                if not task.cancelled():
                    raise
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


async def run(args):
    if not os.environ.get("DISPLAY") or not shutil.which("x11vnc"):
        raise RuntimeError("独立采集服务需要可接管的 Chromium 显示")
    private, output, diagnostics = (Path(path).resolve() for path in (args.state, args.output, args.diagnostics))
    if private == output or output in private.parents:
        raise ValueError("私有执行队列须与可备份的批次目录分开")
    tls = None
    if args.cert and args.key:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(args.cert, args.key)
    elif args.cert or args.key or args.host not in {"127.0.0.1", "localhost"}:
        raise ValueError("仅本机回环允许 HTTP，跨主机派单须使用 TLS")
    with single_instance(private), local_redis() as redis:
        store = DispatchStore(private)
        executor = BrowserExecutor(store, private, output, redis, args.browser)
        loop = asyncio.get_running_loop()

        def control(*arguments):
            future = asyncio.run_coroutine_threadsafe(executor.control(*arguments), loop)
            try:
                return future.result(timeout=4)
            except TimeoutError:
                future.cancel()
                raise DispatchError(503, "browser_control_unavailable") from None

        with ThreadingHTTPServer((args.host, args.port), handler(store, Path(args.registry), control, diagnostics, redis)) as server:
            if tls is not None:
                server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                await executor.run()
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--diagnostics", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8742)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--browser")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
