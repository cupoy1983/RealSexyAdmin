"""Armbian-side client for the Collector's selection API."""

import json
import re
import ssl
from pathlib import Path

import httpx

from app.plugin.infra.crawler.product_jobs.client import ProductJobsClient


class BatchDispatchClient(ProductJobsClient):
    @classmethod
    def from_file(cls, path, **kwargs):
        location = Path(path)
        if location.is_symlink() or location.stat().st_size > 65536:
            raise ValueError("派单服务配置文件无效")
        data = json.loads(location.read_text(encoding="utf-8"))
        if data.get("ca_file") and "transport" not in kwargs:
            context = ssl.create_default_context(cafile=data["ca_file"])
            kwargs["transport"] = httpx.AsyncHTTPTransport(verify=context, trust_env=False)
        return cls(data["api_url"], data["api_key"], **kwargs)

    async def capabilities(self):
        return await self.request("GET", "selection/capabilities")

    @staticmethod
    def path(run_id):
        if type(run_id) is not int or not 0 < run_id < 10**18:
            raise ValueError("批次标识无效")
        return f"selection/batches/{run_id}"

    async def submit(self, run_id, task_id, request):
        return await self.request("PUT", self.path(run_id), json={"task_id": task_id, "request": request})

    async def status(self, run_id):
        return await self.request("GET", self.path(run_id))

    async def diagnostic(self, run_id):
        return await self.request("GET", self.path(run_id) + "/diagnostic")

    async def read_result(self, run_id):
        return await self.request("GET", self.path(run_id) + "/result")

    async def acknowledge(self, run_id, result_hash):
        return await self.request("POST", self.path(run_id) + "/ack", json={"result_hash": result_hash})

    async def reopen(self, run_id):
        return await self.request("POST", self.path(run_id) + "/reopen")

    async def retry(self, run_id, generation):
        return await self.request("POST", self.path(run_id) + "/retry", json={"generation": generation})

    async def cancel(self, run_id):
        return await self.request("DELETE", self.path(run_id))

    async def desktop_command(self, run_id, action, window=None):
        return await self.request("POST", self.path(run_id) + "/desktop", json={"action": action, "window": window})

    async def desktop_frame(self, run_id, window, action, data=None):
        if not re.fullmatch(r"[a-f0-9]{32}", window):
            raise ValueError("接管窗口标识无效")
        return await self.request(
            "POST", self.path(run_id) + "/desktop/" + window,
            json={"action": action, "data": data}, timeout=5,
        )
