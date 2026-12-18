"""Optional, per-upload Playwright evidence. Never persist signed URLs or headers."""

import asyncio
import json
import logging
import re
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from urllib.parse import urlsplit


def image_id(url):
    return sha256(urlsplit(url).path.encode()).hexdigest()[:16] if url else None


class UploadTrace:
    def __init__(self, shots, page, target, label):
        self.page = page
        self.target = target
        self.shots = shots
        self.started = monotonic_ns()
        self.requests = {}
        self.tasks = set()
        self.ambiguous = False
        root = getattr(shots, "directory", None)
        self.folder = None
        if isinstance(root, Path):
            folder = root / "uploads" / f"{self.started}-{label}"
            try:
                folder.mkdir(parents=True, mode=0o700)
                self.folder = folder
            except OSError:
                logging.getLogger(__name__).warning("无法创建上传诊断目录")
        self.listeners = {"request": self.request, "response": self.response, "requestfailed": self.failed}

    def log(self, event, **data):
        if not self.folder:
            return
        row = dict(time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                   elapsed_ms=(monotonic_ns()-self.started)//1_000_000, event=event, **data)
        try:
            with (self.folder / "events.jsonl").open("a", encoding="utf8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            logging.getLogger(__name__).warning("上传诊断写入失败")

    def request(self, request):
        path = urlsplit(request.url).path
        stage = {"getSign.json": "签名", "cosDxmCallBack.json": "回调"}.get(path.rsplit("/", 1)[-1])
        if request.method == "PUT":
            stage = "文件上传"
        if stage and request.method != "OPTIONS":
            info = dict(id=len(self.requests)+1, stage=stage, method=request.method)
            self.requests[request] = info
            self.log("request", **info)

    def failed(self, request):
        if request in self.requests:
            code = re.search(r"net::ERR_[A-Z0-9_]+", request.failure or "")
            self.log("failed", **self.requests[request], error=code[0] if code else "network_error")

    def response(self, response):
        info = self.requests.get(response.request)
        if not info:
            return
        self.log("response", **info, status=response.status)
        if info["stage"] != "文件上传":
            task = asyncio.create_task(self.business_code(response, info))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def business_code(self, response, info):
        try:
            payload = await response.json()
            code = str(payload.get("code", ""))
            self.log("business", **info, code=code if re.fullmatch(r"-?\d{1,10}", code) else None)
        except Exception:
            self.log("business_unavailable", **info)

    async def shot(self, phase, target=None):
        if not self.folder:
            return
        try:
            data = await self.shots.before(self.page, target=target if target is not None else self.target)
            if data:
                (self.folder / f"{phase}.jpg").write_bytes(data)
            self.log("screenshot", phase=phase, saved=bool(data))
        except Exception:
            self.log("screenshot", phase=phase, saved=False)

    async def __aenter__(self):
        if self.folder:
            for name, handler in self.listeners.items():
                self.page.on(name, handler)
            self.log("start")
        return self

    async def __aexit__(self, error, exc, tb):
        if not self.folder:
            return
        try:
            await self.shot("03-error" if error or self.ambiguous else "03-complete")
            if self.tasks:
                await asyncio.wait(list(self.tasks), timeout=1)
            self.log("end", error=error.__name__ if error else None, requests=len(self.requests))
        finally:
            for name, handler in self.listeners.items():
                with suppress(Exception):
                    self.page.remove_listener(name, handler)
            for task in self.tasks:
                task.cancel()

    async def gallery(self, cards, plan):
        if not self.folder:
            return
        try:
            rows = await cards.evaluate_all("""els => els.map(e => [
                e.querySelector('img')?.src || '', e.querySelector('input[type=checkbox]')?.checked !== false
            ])""")
            selected = 0
            for index, (url, checked) in enumerate(rows, 1):
                selected += int(checked)
                self.log("gallery", card=index, selected=checked, position=selected if checked else None,
                         image=image_id(url), planned=plan.index(url)+1 if url in plan else None)
            await self.shot("gallery")
        except Exception:
            self.log("gallery_unavailable")
