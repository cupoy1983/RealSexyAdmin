"""Local noVNC handshake and bounded frame exchange for a dispatched batch."""

import asyncio
import secrets
import time
from dataclasses import dataclass, field

import httpx

from .desktop import DesktopWindowClosed
from .dispatch_progress import amazon_page
from .dispatch_store import DispatchError


@dataclass
class Window:
    identifier: str
    ticket: str
    ends_at: float
    incoming: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    outgoing: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    ready: bool = False


class DispatchAssistance:
    live_desktop = True
    machine_mode = True

    def __init__(self, progress):
        self.progress = progress
        self.command = None
        self.window = None

    def begin_verification(self, code, requested_url, page_url, retry_after):
        previous = self.progress.data.get("verification") or {}
        verification = {"code": code, "url": amazon_page(requested_url) or amazon_page(page_url),
                        "retry_after": max(retry_after, previous.get("retry_after", 0))}
        if not verification["url"]:
            raise DispatchError(409, "original_page_unavailable")
        self.progress.data["verification"] = verification
        self.progress.data.pop("verification_check", None)
        self.progress.data.pop("verification_message", None)
        self.progress.data.pop("desktop_failed", None)
        if not previous:
            self.progress.data["verification_episode"] = self.progress.data.get("verification_episode", 0) + 1
        self.progress.update("waiting_human")
        return verification["retry_after"]

    def observe_retry_after(self, retry_after):
        verification = self.progress.data.get("verification")
        if self.progress.state == "waiting_human" and verification and retry_after > verification["retry_after"]:
            verification["retry_after"] = retry_after
            self.progress.update("waiting_human")

    def end_cooldown(self):
        batch = self.progress.batch
        self.progress.store.end_cooldown(batch["run_id"], batch["generation"], time.time())
        self.progress.state = "running"
        self.progress.data.pop("verification", None)
        self.progress.data.pop("verification_check", None)
        self.progress.data.pop("verification_message", None)
        self.progress.update("running")

    def set_command(self, owner, action, window=None):
        if owner != self.progress.batch["owner"] or self.progress.state != "waiting_human":
            raise DispatchError(409, "batch_not_waiting_for_verification")
        check = self.progress.data.get("verification_check")
        if action == "resume" and check and check["state"] == "pending":
            return {"check_id": check["id"]}
        if self.command is not None:
            raise DispatchError(409, "command_pending")
        if action == "desktop":
            if self.window is not None and self.window.ends_at > time.monotonic():
                if self.window.identifier == window:
                    return {}
                raise DispatchError(409, "window_already_open")
            self.window = Window(window, secrets.token_urlsafe(32), time.monotonic() + 600)
            self.command = {"action": "desktop", "window": window, "ticket": self.window.ticket}
        else:
            check_id = secrets.token_hex(16)
            self.progress.data["verification_check"] = {"id": check_id, "state": "pending"}
            self.progress.update("waiting_human")
            self.command = {"action": action, "check_id": check_id}
            return {"check_id": check_id}
        return {}

    def reject_verification(self, check_id, message):
        check = self.progress.data.get("verification_check")
        if check and check["id"] == check_id and check["state"] == "pending":
            check["state"] = "rejected"
            self.progress.data["verification_message"] = message
            self.progress.update("waiting_human")

    async def viewer(self, owner, identifier, action, data):
        if owner != self.progress.batch["owner"]:
            raise DispatchError(404, "batch_not_found")
        window = self.get_window(identifier)
        if action == "close":
            self.close_window(identifier)
            return {}
        if action == "status":
            return {"connected": window.ready}
        if action == "receive":
            return {"frame": await self.receive(window.outgoing)}
        self.send(window.incoming, data)
        return {}

    def get_window(self, identifier):
        window = self.window
        if window is None or window.identifier != identifier or window.ends_at <= time.monotonic():
            raise DispatchError(409, "window_unavailable")
        return window

    def close_window(self, identifier):
        if self.window and self.window.identifier == identifier:
            self.window = None
        if self.command and self.command.get("window") == identifier:
            self.command = None

    @staticmethod
    async def receive(queue):
        try:
            return await asyncio.wait_for(queue.get(), 0.5)
        except TimeoutError:
            return None

    @staticmethod
    def send(queue, data):
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            raise DispatchError(409, "window_queue_full") from None

    async def post(self, path, *, json, timeout=None):
        request = httpx.Request("POST", "http://localhost/internal")
        try:
            if path.endswith("/heartbeat"):
                data = self.heartbeat(json)
            else:
                data = await self.relay(path.rsplit("/", 1)[-1], json["secret"])
        except DispatchError as error:
            if str(error) == "window_unavailable":
                raise DesktopWindowClosed() from None
            return httpx.Response(error.status, request=request, json={"code": error.status, "data": None})
        return httpx.Response(200, request=request, json={"code": 0, "data": {"secret": data}})

    def heartbeat(self, payload):
        frame = payload.get("secret") or {}
        reason = payload.get("retry_notice")
        if reason and self.progress.state in {"running", "waiting_human"}:
            self.progress.data["retry_reason"] = reason
            self.progress.update(self.progress.state)
        if frame.get("state") == "cooldown":
            self.progress.data.pop("verification_check", None)
            self.progress.update("cooldown", ready_at=frame["resume_at"])
        if frame.get("state") != "desktop":
            return None
        message = frame.get("message")
        desktop_failed = frame.get("desktop_failed", False)
        if (message != self.progress.data.get("verification_message")
                or desktop_failed != self.progress.data.get("desktop_failed", False)):
            self.progress.data.update(verification_message=message, desktop_failed=desktop_failed)
            self.progress.update("waiting_human")
        command, self.command = self.command, None
        return command

    async def relay(self, identifier, packet):
        window = self.get_window(identifier)
        if not secrets.compare_digest(window.ticket, packet["ticket"]):
            raise DispatchError(403, "invalid_window_ticket")
        action = packet["action"]
        if action == "open":
            window.ready = True
        elif action == "close":
            self.close_window(identifier)
        elif action == "receive":
            return await self.receive(window.incoming)
        elif action == "send":
            self.send(window.outgoing, packet["data"])
        return None
