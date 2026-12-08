import fakeredis.aioredis
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.config.setting import settings
from app.core.base_schema import AuthSchema, CoreUserSchema
from app.core.dependencies import get_current_user, redis_getter
from app.core.exceptions import CustomException
from app.plugin.module_selection.collector.auth import machine_auth
from app.plugin.module_selection.platform_session.controller import SessionRouter, SessionWorkerRouter


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    auth = AuthSchema(user=CoreUserSchema(id=1), permissions=["module_selection:research:access"])
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app.include_router(SessionRouter, prefix="/selection")
    app.include_router(SessionWorkerRouter, prefix="/selection")
    app.dependency_overrides[get_current_user] = lambda: auth
    app.dependency_overrides[redis_getter] = lambda: redis
    async def machine(request: Request):
        request.state.collector_id = "office"
        return auth
    app.dependency_overrides[machine_auth] = machine
    async def error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"msg": exc.msg})
    app.add_exception_handler(CustomException, error)
    monkeypatch.setattr(settings, "OPERATION_RECORD_METHOD", [])
    monkeypatch.setenv("SELECTION_SESSION_BROWSER_ORIGINS", '{"office":"http://127.0.0.1:18120"}')
    with TestClient(app) as value:
        yield value, auth


SCOPE = {"collector_id": "office", "platform": "1688", "account": "default"}
BASE = "/selection/platform-session"
WORKER = "/selection/platform-session-worker"


def test_http_status_check_result_and_cache(client):
    api, _ = client
    assert api.get(BASE, params=SCOPE).json()["data"]["state"] == "unknown"
    assert api.post(BASE + "/check", json=SCOPE).status_code == 409
    assert api.post(WORKER + "/poll", json={"platforms": ["1688"]}).status_code == 200
    assert api.get(BASE + "/capabilities").json()["data"]["collectors"] == [{"collector_id": "office", "platforms": ["1688"]}]
    created = api.post(BASE + "/check", json=SCOPE).json()["data"]
    job = api.post(WORKER + "/poll", json={"platforms": ["1688"]}).json()["data"]
    assert created["operation_id"] == job["operation_id"]
    assert api.post(WORKER + "/result", json={"operation_id": job["operation_id"], "secret": job["secret"], "state": "valid", "reason": "verified"}).status_code == 200
    assert api.get(BASE, params=SCOPE).json()["data"]["state"] == "valid"
    assert api.post(BASE + "/check", json=SCOPE).json()["data"]["cached"]


def test_permissions_query_validation_and_worker_isolation(client):
    api, auth = client
    assert api.get(BASE, params={**SCOPE, "account": "../escape"}).status_code == 422
    assert api.get(WORKER + "/state", params={**SCOPE, "collector_id": "other"}).status_code == 403
    auth.permissions = []
    assert api.get(BASE, params=SCOPE).status_code == 403


def test_one_time_entry_only_initiator_can_claim(client):
    api, auth = client
    api.post(WORKER + "/poll", json={"platforms": ["1688"]})
    created = api.post(BASE + "/access", json=SCOPE).json()["data"]
    job = api.post(WORKER + "/poll", json={"platforms": ["1688"]}).json()["data"]
    token = "1795580000." + "a" * 32 + "." + "b" * 64
    assert api.post(WORKER + "/result", json={"operation_id": job["operation_id"], "secret": job["secret"],
        "state": "verification_required", "reason": "verification_failed", "token": token}).status_code == 200
    path = BASE + "/operation/" + created["operation_id"]
    assert "secret" not in api.get(path).json()["data"]
    auth.user.id = 2
    assert api.post(path + "/entry").status_code == 409
    auth.user.id = 1
    assert api.post(path + "/entry").json()["data"]["secret"]["url"].startswith("http://127.0.0.1:18120/entry#access=")
    assert "secret" not in api.post(path + "/entry").json()["data"]
