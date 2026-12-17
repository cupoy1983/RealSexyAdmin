"""Internal HTTP handler for the selection-specific Collector service."""

import base64
import json
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError

from app.plugin.infra.crawler.service_auth import ServiceAuthError, authenticate

from .diagnostic_cache import read_cached_evidence
from .diagnostics import read_archive
from .dispatch_store import DispatchError
from .schema import CollectionRequest


class DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(gt=0)
    request: CollectionRequest


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=1)


class DesktopCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["desktop", "resume"]
    window: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class DesktopFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["status", "send", "receive", "close"]
    data: str | None = Field(default=None, max_length=87384)


def handler(store, registry, control=None, diagnostics=None, redis=None):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def log_message(self, *_):
            pass

        def reply(self, status, data=None, message="success"):
            body = json.dumps(
                {"code": 0 if status < 400 else status, "data": data, "msg": message}, ensure_ascii=False,
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def read_json(self, model, limit):
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= limit or self.headers.get_content_type() != "application/json":
                raise DispatchError(422, "invalid_request")
            return model.model_validate_json(self.rfile.read(size))

        def dispatch(self):
            try:
                try:
                    owner = authenticate(registry, self.headers.get("Authorization"))
                except ServiceAuthError:
                    raise DispatchError(401, "unauthorized") from None
                if self.command == "GET" and self.path == "/v1/selection/capabilities":
                    return self.reply(200, {"protocol_version": 1, "max_running": 1, "sources": ["amazon"]})
                desktop = re.fullmatch(r"/v1/selection/batches/([1-9][0-9]{0,17})/desktop(?:/([a-f0-9]{32}))?", self.path)
                if self.command == "POST" and desktop and control is not None:
                    if desktop[2] is None:
                        command = self.read_json(DesktopCommand, 1024)
                        if (command.action == "desktop") != bool(command.window):
                            raise DispatchError(422, "invalid_desktop_command")
                        return self.reply(200, control(owner, int(desktop[1]), command.action, command.window, None))
                    packet = self.read_json(DesktopFrame, 96000)
                    if packet.action == "send":
                        if not packet.data or not 0 < len(base64.b64decode(packet.data, validate=True)) <= 65536:
                            raise DispatchError(422, "invalid_desktop_frame")
                    return self.reply(200, control(owner, int(desktop[1]), packet.action, desktop[2], packet.data))
                match = re.fullmatch(r"/v1/selection/batches/([1-9][0-9]{0,17})(/result|/ack|/reopen|/retry|/diagnostic)?", self.path)
                if not match:
                    raise DispatchError(404, "not_found")
                run_id, operation = int(match[1]), (self.command, match[2])
                if operation == ("PUT", None):
                    request = self.read_json(DispatchRequest, 65536)
                    return self.reply(200, store.submit(owner, run_id, request.model_dump(mode="json")))
                if operation == ("GET", None):
                    return self.reply(200, store.status(owner, run_id))
                if operation == ("GET", "/diagnostic") and diagnostics is not None:
                    task_id = store.task_id(owner, run_id)
                    evidence = read_cached_evidence(redis, task_id, run_id) if redis is not None else None
                    if evidence is None:
                        progress = store.status(owner, run_id).get("progress") or {}
                        reference = (progress.get("diagnostic_ref") or "").rsplit("/", 1)[-1]
                        if not reference.startswith("redis-"):
                            evidence = read_archive(diagnostics, task_id, run_id)
                    return self.reply(200, evidence)
                if operation == ("GET", "/result"):
                    return self.reply(200, store.result(owner, run_id))
                if operation == ("POST", "/ack"):
                    receipt = self.read_json(Receipt, 512)
                    return self.reply(200, store.acknowledge(owner, run_id, receipt.result_hash))
                if operation == ("POST", "/reopen"):
                    return self.reply(200, store.request_reopen(owner, run_id))
                if operation == ("POST", "/retry"):
                    retry = self.read_json(RetryRequest, 512)
                    return self.reply(200, store.retry(owner, run_id, retry.generation, time.time()))
                if operation == ("DELETE", None):
                    return self.reply(200, store.cancel(owner, run_id))
                raise DispatchError(404, "not_found")
            except DispatchError as error:
                return self.reply(error.status, message=str(error))
            except (ValueError, ValidationError, UnicodeError):
                return self.reply(422, message="invalid_request")
            except (OSError, sqlite3.Error, RedisError):
                return self.reply(503, message="service_unavailable")

        do_GET = dispatch
        do_POST = dispatch
        do_PUT = dispatch
        do_DELETE = dispatch

    return Handler
