import hashlib
import hmac
import json
import math
import re
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import ValidationError

from app.plugin.module_product.dianxiaomi_workflow import LISTING_BATCH_BYTES
from .schema import JobError, JobRequest, ProductReference, ProductTitleRequest
from .dianxiaomi_queue import ClaimBatch, ClaimSwitch


def authenticate(path, header):
    from ..service_auth import authenticate as verify, ServiceAuthError
    try:
        return verify(path, header)
    except ServiceAuthError:
        raise JobError(401, "unauthorized") from None


def handler(store, registry, claim_queue=None, claim_shops=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, data=None, reason="success"):
            body = json.dumps({"code": 0 if status < 400 else status, "msg": reason, "data": data}, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def dispatch(self):
            try:
                self.connection.settimeout(10)
                owner = authenticate(registry, self.headers.get("Authorization"))
                target = urlsplit(self.path)
                if target.query:
                    raise JobError(422, "invalid_request")
                if claim_queue is not None and target.path.startswith("/v1/dianxiaomi/"):
                    return self.dispatch_claim(owner, target.path)
                if self.command == "GET" and target.path == "/v1/capabilities":
                    return self.reply(200, {"protocol_version": 1, "result_version": 1, "platforms": ["1688"],
                                            "states": ["queued","running","succeeded","failed","needs_login","needs_verification"],
                                            "max_running": 1, "idempotency_retention_seconds": store.retention,
                                            "save_modes": ["overwrite", "history"], "default_save_mode": "overwrite",
                                            "current_product_lookup": True, "product_results_shared_across_sessions": True})
                if self.command == 'POST' and target.path in {'/v1/products/current', '/v1/products/titles'}:
                    if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                        raise JobError(422, 'invalid_request')
                    size = int(self.headers.get('Content-Length', '0'))
                    limit = 16384 if target.path.endswith('/titles') else 8192
                    if not 0 < size <= limit:
                        raise JobError(422, 'invalid_request')
                    body = self.rfile.read(size)
                    if target.path.endswith('/titles'):
                        request = ProductTitleRequest.model_validate_json(body)
                        return self.reply(200, store.current_product_titles(owner, request.offer_ids))
                    reference = ProductReference.model_validate_json(body).model_dump(mode='json')
                    return self.reply(200, store.current_product(owner, reference))
                if self.command == "POST" and target.path in ("/v1/jobs", "/v1/jobs/start"):
                    if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                        raise JobError(422, "invalid_request")
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 8192:
                        raise JobError(422, "invalid_request")
                    key = self.headers.get("Idempotency-Key", "")
                    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
                        raise JobError(422, "invalid_idempotency_key")
                    request = JobRequest.model_validate_json(self.rfile.read(size)).model_dump(mode="json")
                    job, replayed = store.submit(owner, key, request, reuse_current=target.path.endswith('/start'))
                    return self.reply(200 if replayed else 202, {**job, "replayed": replayed})
                match = re.fullmatch(r"/v1/jobs/([a-f0-9]{32})(/result)?", target.path)
                if self.command == "GET" and match:
                    return self.reply(200, store.get(owner, match[1], result=bool(match[2]),
                                                     include_result=self.headers.get('X-Collector-Include-Result') == '1'))
                raise JobError(404, "not_found")
            except JobError as error:
                return self.reply(error.status, error.data, error.reason)
            except (ValueError, ValidationError, KeyError, TypeError, UnicodeError):
                return self.reply(422, reason="invalid_request")
            except Exception:
                return self.reply(503, reason="service_unavailable")

        def dispatch_claim(self, owner, path):
            prefix = "/v1/dianxiaomi/"
            if self.command == "GET" and path == prefix + "queue":
                return self.reply(200, claim_queue.overview(owner))
            if self.command == "GET" and path == prefix + "shops" and claim_shops is not None:
                return self.reply(200, claim_shops())
            match = re.fullmatch(prefix + r"jobs/([a-f0-9]{32})(/result)?", path)
            if self.command == "GET" and match:
                return self.reply(200, claim_queue.get(owner, match[1], result=bool(match[2])))
            if self.command != "POST" or path not in {prefix + "jobs", prefix + "switch"}:
                raise JobError(404, "not_found")
            size = int(self.headers.get("Content-Length", "0"))
            limit = LISTING_BATCH_BYTES if path == prefix + "jobs" else 8192
            if not 0 < size <= limit or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise JobError(422, "invalid_request")
            body = self.rfile.read(size)
            if path == prefix + "switch":
                enabled = ClaimSwitch.model_validate_json(body).enabled
                claim_queue.set_enabled(enabled)
                return self.reply(200, claim_queue.overview(owner))
            key = self.headers.get("Idempotency-Key", "")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
                raise JobError(422, "invalid_idempotency_key")
            request = ClaimBatch.model_validate_json(body).model_dump(mode="json", exclude_none=True)
            job, replayed = claim_queue.submit(owner, key, request)
            return self.reply(200 if replayed else 202, {**job, "replayed": replayed})

        do_GET = dispatch
        do_POST = dispatch
    return Handler
