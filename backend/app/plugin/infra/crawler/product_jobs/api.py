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
from .capture_batches import BatchSettings, BatchSubmit
from .schema import JobError, JobRequest, ProductReference, ProductTitleRequest
from .dianxiaomi_queue import ClaimBatch, ClaimSwitch, CoverageQuery, Preparation


def authenticate(path, header):
    from ..service_auth import authenticate as verify, ServiceAuthError
    try:
        return verify(path, header)
    except ServiceAuthError:
        raise JobError(401, "unauthorized") from None


def handler(store, registry, claim_queue=None, claim_shops=None, category_sync=None, verify_delete=None, *, batches=None):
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
                if batches is not None and target.path.startswith("/v1/capture-batch/"):
                    return self.dispatch_capture_batch(owner, target.path.removeprefix("/v1/capture-batch/"))
                if claim_queue is not None and target.path.startswith("/v1/dianxiaomi/"):
                    return self.dispatch_claim(owner, target.path)
                if self.command == "GET" and target.path == "/v1/products/collection-times":
                    return self.reply(200, store.collection_times(owner))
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

        def dispatch_capture_batch(self, owner, action):
            if self.command == "GET" and action == "overview":
                return self.reply(200, batches.overview(owner))
            size = int(self.headers.get("Content-Length", "0"))
            if self.command != "POST" or not 0 < size <= 1_500_000:
                raise JobError(422, "invalid_request")
            body = self.rfile.read(size)
            if action == "submit":
                return self.reply(202, batches.submit(owner, BatchSubmit.model_validate_json(body)))
            if action == "settings":
                return self.reply(200, batches.settings(owner, BatchSettings.model_validate_json(body)))
            payload = json.loads(body)
            if action == "inspect":
                links = payload["links"]
                if not isinstance(links,list) or len(links) > 5000:
                    raise JobError(422,"invalid_request")
                return self.reply(200,batches.inspect(owner,links))
            if action == "discovery-status":
                return self.reply(200,batches.discovery_status(owner,payload["job_id"]))
            if action == "discover":
                return self.reply(202, batches.discover(owner, payload["url"], payload["session_name"], payload["request_id"]))
            if action == "review":
                return self.reply(200,batches.review(owner,int(payload["id"])))
            if action == "reviews":
                page, size = int(payload.get("page",1)), int(payload.get("size",20))
                if not 1 <= page <= 100000 or not 1 <= size <= 500:
                    raise JobError(422,"invalid_page")
                return self.reply(200,batches.reviews(owner,payload["state"],payload.get("batch_id"),payload.get("keyword",""),page,size))
            if action == "edit":
                return self.reply(200,batches.change_review(owner,int(payload["id"]),int(payload["version"]),
                    int(payload["actor_id"]),patch=payload.get("patch"),action=payload.get("action")))
            if action == "import":
                batches.enqueue_import(owner,str(payload["import_id"]),int(payload["actor_id"]),payload["items"])
                return self.reply(202,{})
            if action == "imports":
                return self.reply(200,batches.imports(owner))
            if action == "claim-import":
                return self.reply(200,batches.claim_import(owner))
            if action == "claim-notice":
                return self.reply(200,batches.claim_notice(owner))
            if action == "ack-notice":
                batches.acknowledge_notice(owner,payload["id"])
                return self.reply(200,{})
            if action == "import-result":
                batches.import_result(owner,payload)
                return self.reply(200, {})
            if action == "control":
                batches.control(owner, payload["action"], payload.get("batch_id"), payload.get("item_id"))
                return self.reply(200, batches.overview(owner))
            if action == "items":
                page, size = int(payload.get("page", 1)), int(payload.get("size", 20))
                if not 1 <= page <= 100000 or not 1 <= size <= 100:
                    raise JobError(422, "invalid_page")
                return self.reply(200, batches.items(owner, payload["batch_id"], page, size))
            raise JobError(404, "not_found")

        def dispatch_claim(self, owner, path):
            prefix = "/v1/dianxiaomi/"
            if category_sync and path == prefix + "category-catalog" and self.command in ("GET", "POST"):
                return self.reply(200, category_sync(self.command == "POST"))
            if self.command == "GET" and path == prefix + "queue":
                return self.reply(200, claim_queue.overview(owner))
            if self.command == "GET" and path == prefix + "shops" and claim_shops is not None:
                return self.reply(200, claim_shops())
            match = re.fullmatch(prefix + r"jobs/([a-f0-9]{32})(/result)?", path)
            deletion = re.fullmatch(prefix + r"jobs/([a-f0-9]{32})/delete", path)
            if self.command == "POST" and deletion and verify_delete:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192:
                    raise JobError(422, "invalid_request")
                data = json.loads(self.rfile.read(size))
                if data == {"scope": "batch"}:
                    selection = None
                elif isinstance(data, dict) and set(data) == {"source_url", "platform", "name"} and all(
                    isinstance(v, str) and v for v in data.values()
                ):
                    selection = data["source_url"], data["platform"], data["name"]
                else:
                    raise JobError(422, "invalid_request")
                try:
                    claim_queue.delete_verified(owner, deletion[1], selection, verify_delete)
                except ValueError as exc:
                    return self.reply(200, {"blocked": str(exc)})
                return self.reply(200, claim_queue.overview(owner))
            if self.command == "GET" and match:
                return self.reply(200, claim_queue.get(owner, match[1], result=bool(match[2])))
            if self.command != "POST" or path not in {
                prefix + "jobs", prefix + "switch", prefix + "preflight", prefix + "coverage", prefix + "category-history",
            }:
                raise JobError(404, "not_found")
            size = int(self.headers.get("Content-Length", "0"))
            limit = 8192 if path in {prefix + "switch", prefix + "category-history"} else LISTING_BATCH_BYTES
            if not 0 < size <= limit or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise JobError(422, "invalid_request")
            body = self.rfile.read(size)
            if path == prefix + "category-history":
                data = json.loads(body)
                if not isinstance(data, dict) or set(data) != {"after"} or type(data["after"]) is not int or not 0 <= data["after"] <= 2147483647:
                    raise JobError(422, "invalid_request")
                return self.reply(200, claim_queue.category_history(owner, data["after"]))
            if path == prefix + "coverage":
                query = CoverageQuery.model_validate_json(body)
                return self.reply(200, claim_queue.covered_urls(owner, query.shops))
            if path == prefix + "preflight":
                return self.reply(200, claim_queue.preflight(owner, ClaimBatch.model_validate_json(body)))
            if path == prefix + "switch":
                enabled = ClaimSwitch.model_validate_json(body).enabled
                claim_queue.set_enabled(enabled)
                return self.reply(200, claim_queue.overview(owner))
            key = self.headers.get("Idempotency-Key", "")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
                raise JobError(422, "invalid_idempotency_key")
            payload = json.loads(body)
            stage = Preparation.model_validate(payload) if isinstance(payload, dict) and "preparation" in payload else None
            request = (stage.batch if stage else ClaimBatch.model_validate(payload)).model_dump(mode="json", exclude_none=True)
            action = stage.preparation if stage else None
            if action == "reserve":
                if "listings" in request:
                    raise JobError(422, "invalid_preparation")
                request["preparing"] = True
            elif action:
                return self.reply(200, claim_queue.update_preparation(
                    owner, key, stage.job_id, request, action
                ))
            job, replayed = claim_queue.submit(owner, key, request, check_new=claim_queue.check_new_submission)
            return self.reply(200 if replayed else 202, {**job, "replayed": replayed})

        do_DELETE = dispatch
        do_GET = dispatch
        do_POST = dispatch
    return Handler
