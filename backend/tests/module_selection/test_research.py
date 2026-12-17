import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.setting import settings
from app.core.base_model import MappedBase
from app.core.base_schema import AuthSchema, CoreUserSchema
from app.core.dependencies import db_getter, get_current_user
from app.core.exceptions import CustomException
from app.modules.system.user.model import UserModel
from app.plugin.module_selection.category.controller import CategoryRouter
from app.plugin.module_selection.category.model import CategoryModel
from app.plugin.module_selection.collection import worker
from app.plugin.module_selection.collection.schema import CollectionResult
from app.plugin.module_selection.research.controller import ResearchRouter
from app.plugin.module_selection.research.model import ResearchRunModel
from app.plugin.module_selection.research.service import utcnow
from app.plugin.module_selection.scripts.sync_selection_menu import sync_menu


def test_verification_notice_uses_production_research_entry(monkeypatch):
    from app.plugin.module_selection.research.assistance_notification import reminder_text

    monkeypatch.setenv("SELECTION_RESEARCH_URL", "https://fixture.invalid/#/selection/research")
    text = reminder_text(168, 169, 1796660000)
    assert "https://fixture.invalid/#/selection/research" in text
    assert "127.0.0.1" not in text

def test_waiting_dispatch_reminds_once_at_noon_and_six_beijing_time(monkeypatch):
    import json

    from app.plugin.module_selection.collector import dispatch, reliability

    async def scenario():
        async with notification_cache() as redis:
            client = AsyncMock()
            client.capabilities.return_value = {"protocol_version": 1}
            dispatcher = dispatch.Dispatcher(1, client, redis)
            dispatcher.reserve = AsyncMock(return_value=dispatch.Dispatch(184, 176, "active", 1, {}))
            dispatcher.mark = AsyncMock()

            async def poll(day, utc_hour, minute, state="waiting_human"):
                now = datetime(2026, 12, day, utc_hour, minute, tzinfo=UTC)
                monkeypatch.setattr(dispatch, "time", now.timestamp)
                client.status.return_value = {"state": state, "progress": {"verification_episode": 1}}
                await dispatcher.step()

            async def events():
                return {json.loads(member)[0] for member in await redis.zrange(reliability.QUEUE, 0, -1)}

            notice = "batch:176:184:verification:dispatch"
            await poll(17, 3, 59)
            assert await events() == {f"{notice}:1"}
            await poll(17, 4, 0)
            await poll(17, 4, 2, "waiting_reopen")
            await poll(17, 10, 0)
            reminders = {f"{notice}:reminder:20261217:12", f"{notice}:reminder:20261217:18"}
            assert await events() == {f"{notice}:1", *reminders}
            await poll(18, 4, 0, "cooldown")
            await poll(18, 4, 5)
            await poll(18, 10, 0, "running")
            assert await events() == {f"{notice}:1", *reminders}
            await poll(19, 4, 0)
            assert await events() == {f"{notice}:1", *reminders, f"{notice}:reminder:20261219:12"}

    asyncio.run(scenario())


@pytest.fixture
def machine(research, monkeypatch, tmp_path):
    import hashlib
    import json

    from app.plugin.module_selection.collector.controller import CollectorRouter

    client, sessions, auth = research
    client.app.include_router(CollectorRouter, prefix="/selection")
    client.app.state.redis = AsyncMock()
    client.app.state.redis.exists.return_value = 0
    key = "selw_" + "a" * 43
    registry = tmp_path / "workers.json"
    record = {"id": "fixture", "user_id": 1, "enabled": True, "token_sha256": hashlib.sha256(key.encode()).hexdigest()}
    registry.write_text(json.dumps({"workers": [record]}))
    monkeypatch.setenv("SELECTION_WORKER_REGISTRY", str(registry))

    async def enable():
        async with sessions.begin() as db:
            await db.execute(update(UserModel).where(UserModel.id == 1).values(is_superuser=True))
    asyncio.run(enable())
    yield client, sessions, registry, record, {"Authorization": "Bearer " + key}


def test_machine_lease_and_result_reuse_research_protocol(machine):
    client, _, _, _, headers = machine
    base = "/selection/collector"
    assert client.get(base + "/capabilities").status_code == 401
    assert client.get(base + "/capabilities", headers=headers).status_code == 200
    created = client.post(BASE + "/create", json=FORM).json()["data"]
    job = client.post(base + "/claim", headers=headers, json={"protocol_version": 2}).json()["data"]
    assert job["task_id"] == created["id"]
    path = base + f'/{job["task_id"]}/runs/{job["run_id"]}'
    assert client.post(path + "/heartbeat", json={"token": job["token"]}, headers=headers).status_code == 200
    body = result_body(job)
    assert client.post(path + "/result", json=body, headers=headers).status_code == 200
    assert client.post(path + "/result", json=body, headers=headers).json()["data"]["replayed"]
    assert client.post(base + "/create", json=FORM, headers=headers).status_code == 404
    # Remove the human-auth fixture override to check the real JWT boundary.
    from app.core.dependencies import redis_getter

    client.app.dependency_overrides[redis_getter] = lambda: AsyncMock()
    client.app.dependency_overrides.pop(get_current_user)
    assert client.post(BASE + "/create", json=FORM, headers=headers).status_code == 401


def test_independent_dispatch_defers_failure_and_replays_committed_result(machine, tmp_path):
    from sqlalchemy import func, select

    from app.plugin.module_selection.collection.dispatch_store import DispatchStore
    from app.plugin.module_selection.collector.dispatch import Dispatcher
    from app.plugin.module_selection.research.model import DailyProductModel, ProductObservationModel

    api, sessions, _, _, _ = machine
    first = api.post(BASE + "/create", json=FORM).json()["data"]["id"]
    second = api.post(BASE + "/create", json=FORM).json()["data"]["id"]
    store = DispatchStore(tmp_path / "collector")

    class Client:
        lose_receipt = True
        retry_at = 0

        async def capabilities(self):
            return {"protocol_version": 1}

        async def submit(self, run_id, task_id, request):
            return store.submit("armbian", run_id, {"task_id": task_id, "request": request})

        async def status(self, run_id):
            return store.status("armbian", run_id)

        async def retry(self, run_id, generation):
            return store.retry("armbian", run_id, generation, self.retry_at)

        async def read_result(self, run_id):
            return store.result("armbian", run_id)

        async def acknowledge(self, run_id, digest):
            if self.lose_receipt:
                self.lose_receipt = False
                raise httpx.ReadError("fixture lost acknowledgment")
            return store.acknowledge("armbian", run_id, digest)

    async def observations():
        async with sessions() as db:
            return await db.scalar(select(func.count()).select_from(ProductObservationModel))

    def finish(batch):
        request = batch["request"]["request"]
        raw = result_body({"token": "", "request": request})["result"]
        result = CollectionResult.model_validate(raw)
        store.finish(batch["run_id"], batch["generation"], result.model_dump(mode="json"))

    async def scenario():
        from time import time

        collector = Client()
        dispatcher = Dispatcher(1, collector, notification_cache(), sessions)
        await dispatcher.step()
        unfinished = store.claim(time())
        assert unfinished["request"]["task_id"] == first
        due = time() + 60
        store.checkpoint(unfinished["run_id"], unfinished["generation"], "retry_waiting",
                         {"partial_result": {"products": ["fixture"]}}, ready_at=due)
        await dispatcher.step()
        assert await observations() == 0
        await dispatcher.step()
        another = store.claim(time())
        assert another["request"]["task_id"] == second
        finish(another)
        with pytest.raises(httpx.ReadError):
            await dispatcher.step()
        assert await observations() == 1
        await Dispatcher(1, collector, notification_cache(), sessions).step()
        assert await observations() == 1
        assert store.status("armbian", another["run_id"])["state"] == "acknowledged"
        async with sessions.begin() as db:
            deferred = await db.get(ResearchRunModel, unfinished["run_id"])
            deferred.lease_until = utcnow() - timedelta(seconds=1)
        collector.retry_at = due + 1
        await dispatcher.step()
        resumed = store.claim(due + 1)
        assert resumed["run_id"] == unfinished["run_id"]
        assert resumed["progress"]["partial_result"]["products"] == ["fixture"]
        finish(resumed)
        await dispatcher.step()
        assert await observations() == 2
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(DailyProductModel)) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("machine_route", [False, True])
def test_batch_alert_sent_once_after_result_commit(machine, tmp_path, monkeypatch, machine_route):
    from app.plugin.infra.integration.dingtalk_ai_notifications import AIGroupNotification
    from app.plugin.module_selection.collector import reliability

    client, sessions, _, _, headers = machine
    cache = client.app.state.redis = notification_cache()
    config = AIGroupNotification("fixture", ("fixture-app", "fixture-secret"))
    monkeypatch.setattr(reliability, "load_ai_notification_config", lambda: config)
    assert client.post(BASE + "/create", json=FORM).status_code == 200
    base = "/selection/collector" if machine_route else BASE
    headers = headers if machine_route else {}
    job = client.post(base + "/claim", headers=headers, json={"protocol_version": 2}).json()["data"]
    path = base + f'/{job["task_id"]}/runs/{job["run_id"]}/result'
    body = result_body(job, status="partial", issues=[
        {"stage": "detail", "code": "detail_asin_missing", "message": "private diagnostic"},
    ])
    body["result"]["products"][0]["detail_status"] = "failed"

    committed_states = []

    async def verify_commit(redis, target, message):
        async with sessions() as db:
            row = await db.get(ResearchRunModel, job["run_id"])
            committed_states.append(row.status if row else None)
        return "fixture-receipt"

    send = AsyncMock(side_effect=verify_commit)
    monkeypatch.setattr(reliability, "send_ai_group_notice", send)
    assert client.post(path, headers=headers, json=body).status_code == 200
    assert client.post(path, headers=headers, json=body).json()["data"]["replayed"]
    send.assert_awaited_once()
    assert committed_states == ["partial"]
    _, target, message = send.await_args.args
    assert target == config
    assert "主商品 ASIN 缺失" in message and "private diagnostic" not in message
    assert sum(key.startswith("selection:collector:reliability:sent:") for key in cache.values) == 1


def test_machine_revocation_expiry_and_disabled_user(machine):
    import json

    client, sessions, registry, record, headers = machine
    path = "/selection/collector/capabilities"
    record["enabled"] = False
    registry.write_text(json.dumps({"workers": [record]}))
    assert client.get(path, headers=headers).status_code == 401
    record.update(enabled=True, expires_at="2000-01-01T00:00:00Z")
    registry.write_text(json.dumps({"workers": [record]}))
    assert client.get(path, headers=headers).status_code == 401
    record.pop("expires_at")
    registry.write_text(json.dumps({"workers": [record]}))

    async def disable():
        async with sessions.begin() as db:
            await db.execute(update(UserModel).where(UserModel.id == 1).values(status=1))
    asyncio.run(disable())
    assert client.get(path, headers=headers).status_code == 403


def test_machine_follows_current_role_permissions(machine):
    from app.modules.system.menu.model import MenuModel
    from app.modules.system.role.model import RoleMenusModel, RoleModel
    from app.modules.system.user.model import UserRolesModel

    client, sessions, _, _, headers = machine

    async def grant():
        async with sessions.begin() as db:
            await db.execute(update(UserModel).where(UserModel.id == 1).values(is_superuser=False))
            db.add(RoleModel(id=900, name="Fixture role", code="fixture_collector"))
            db.add(MenuModel(id=900, name="Fixture permission", permission="module_selection:research:access"))
            await db.flush()
            db.add_all([UserRolesModel(user_id=1, role_id=900), RoleMenusModel(role_id=900, menu_id=900)])
    asyncio.run(grant())
    path = "/selection/collector/capabilities"
    assert client.get(path, headers=headers).status_code == 200

    async def revoke():
        async with sessions.begin() as db:
            await db.execute(update(MenuModel).where(MenuModel.id == 900).values(status=1))
    asyncio.run(revoke())
    assert client.get(path, headers=headers).status_code == 403

FORM = {"category_id": 1, "keyword": "sample keyword", "postal_code": "10001",
        "max_pages": 1, "max_products": 2, "interval_seconds": 3}
BASE = "/selection/research-task"


@pytest.fixture
def research(tmp_path, monkeypatch):
    path = tmp_path / "research.db"
    engine = create_engine(f"sqlite:///{path}")
    MappedBase.metadata.create_all(engine)
    engine.dispose()
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def seed():
        async with sessions.begin() as db:
            db.add_all([UserModel(id=n, username=f"fixture_{n}", name=f"fixture_{n}", password="fixture") for n in (1, 2)])
            db.add(CategoryModel(id=1, code="sample", name="Sample category", sibling_key="0:sample category", source="manual"))
    asyncio.run(seed())
    auth = AuthSchema(user=CoreUserSchema(id=1), permissions=["module_selection:research:access"])

    async def database():
        async with sessions.begin() as db:
            yield db
    app = FastAPI()
    app.state.redis = notification_cache()
    app.include_router(ResearchRouter, prefix="/selection")
    app.include_router(CategoryRouter, prefix="/selection")
    app.dependency_overrides[db_getter] = database
    app.dependency_overrides[get_current_user] = lambda: auth

    async def handler(request, error):
        return JSONResponse(status_code=error.status_code, content={"msg": error.msg})
    app.add_exception_handler(CustomException, handler)
    monkeypatch.setattr(settings, "OPERATION_RECORD_METHOD", [])
    with TestClient(app) as client:
        yield client, sessions, auth
    asyncio.run(async_engine.dispose())


def create_claim(client):
    created = client.post(BASE + "/create", json=FORM)
    assert created.status_code == 200, created.text
    job = client.post(BASE + "/claim").json()["data"]
    assert job["task_id"] == created.json()["data"]["id"]
    return job


class AssistanceCache:
    def __init__(self):
        self.values = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None, nx=False):
        assert ex is None or ex <= 610 or ":sent:" in key or key.endswith(":status")
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def getdel(self, key):
        return self.values.pop(key, None)

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)


def notification_cache():
    from fakeredis.aioredis import FakeRedis

    class Cache(FakeRedis):
        def lock(self, *args, **kwargs):
            lock = AsyncMock()
            lock.acquire.return_value = True
            return lock

        @property
        def values(self):
            return self._values

        async def set(self, key, value, **kwargs):
            self._values[key] = value
            return await super().set(key, value, **kwargs)

    cache = Cache(decode_responses=True)
    cache._values = {}
    return cache


def assistance_frame(frame_id="a" * 32):
    return {"state": "waiting", "code": "human_verification", "frame_id": frame_id,
            "image": "/9j/2Q==", "width": 100, "height": 100}


def test_assistance_round_trip_commands_once_and_close(research):
    client, _, _ = research
    client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    beat, view = endpoint(job, "heartbeat"), endpoint(job, "assistance")
    payload = {"token": job["token"], "secret": assistance_frame()}
    assert client.post(beat, json=payload).status_code == 200
    assert client.get(view).json()["data"]["secret"]["frame_id"] == "a" * 32
    command = {"action": "click", "frame_id": "a" * 32, "x": 20, "y": 30}
    assert client.post(view, json=command).status_code == 200
    assert client.post(view, json=command).status_code == 409
    reply = client.post(beat, json=payload).json()["data"]["secret"]
    assert reply["action"] == "click" and reply["x"] == 20
    assert client.post(beat, json=payload).json()["data"]["secret"] is None
    assert client.post(beat, json={"token": job["token"], "secret": {"state": "closed", "code": "human_verification"}}).status_code == 200
    state = client.get(view).json()["data"]["secret"]
    assert state["state"] == "closed" and "image" not in state
    assert all(key.endswith(":status") for key in client.app.state.redis.values)


def test_assistance_status_survives_missing_frame_and_cooldown(research):
    client, _, _ = research
    client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    beat, view = endpoint(job, "heartbeat"), endpoint(job, "assistance")

    def publish(state, **fields):
        return client.post(beat, json={
            "token": job["token"],
            "secret": {"state": state, "code": "human_verification", "reload_supported": True, **fields},
        })

    assert publish("preparing").status_code == 200
    assert client.get(view).json()["data"]["secret"]["state"] == "preparing"
    assert publish("frame_unavailable").status_code == 200
    assert client.get(view).json()["data"]["secret"]["state"] == "frame_unavailable"
    assert client.post(view, json={"action": "resume", "frame_id": "a" * 32}).status_code == 409
    assert client.post(view, json={"action": "reload"}).status_code == 200
    assert publish("frame_unavailable").json()["data"]["secret"]["action"] == "reload"
    assert publish("frame_unavailable").json()["data"]["secret"] is None
    assert publish("cooldown", resume_at=2000000000).status_code == 200
    status = client.get(view).json()["data"]["secret"]
    assert status["state"] == "cooldown" and status["resume_at"] == 2000000000
    assert "image" not in status
    assert client.post(view, json={"action": "reload"}).status_code == 409


def test_assistance_rejects_stale_frame_wrong_lease_and_cancelled_task(research):
    client, _, _ = research
    client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    beat, view = endpoint(job, "heartbeat"), endpoint(job, "assistance")
    assert client.post(beat, json={"token": "x" * 32, "secret": assistance_frame()}).status_code == 409
    assert client.post(beat, json={"token": job["token"], "secret": assistance_frame()}).status_code == 200
    assert client.post(view, json={"action": "resume", "frame_id": "b" * 32}).status_code == 409
    assert client.post(view, json={"action": "click", "frame_id": "a" * 32, "x": 100, "y": 20}).status_code == 409
    assert client.post(f'{BASE}/cancel/{job["task_id"]}').status_code == 200
    assert client.get(view).status_code == 409
    assert client.post(view, json={"action": "resume", "frame_id": "a" * 32}).status_code == 409


def test_identical_live_frame_does_not_expire_only_because_worker_rotated_id(research):
    client, _, _ = research
    client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    beat, view = endpoint(job, "heartbeat"), endpoint(job, "assistance")
    assert client.post(beat, json={"token": job["token"], "secret": assistance_frame()}).status_code == 200
    assert client.post(beat, json={"token": job["token"], "secret": assistance_frame("b" * 32)}).status_code == 200
    assert client.get(view).json()["data"]["secret"]["frame_id"] == "a" * 32
    assert client.post(view, json={"action": "click", "frame_id": "a" * 32, "x": 20, "y": 30}).status_code == 200


def test_changed_frame_still_rejects_previous_screen_coordinates(research):
    client, _, _ = research
    client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    beat, view = endpoint(job, "heartbeat"), endpoint(job, "assistance")
    client.post(beat, json={"token": job["token"], "secret": assistance_frame()})
    changed = assistance_frame("b" * 32)
    changed["image"] = "/9gA/9k="
    assert client.post(beat, json={"token": job["token"], "secret": changed}).status_code == 200
    assert client.post(view, json={"action": "click", "frame_id": "a" * 32, "x": 20, "y": 30}).status_code == 409


def test_machine_can_publish_but_cannot_issue_human_commands(machine):
    client, _, _, _, headers = machine
    client.app.state.redis = AssistanceCache()
    client.post(BASE + "/create", json=FORM)
    base = "/selection/collector"
    job = client.post(base + "/claim", headers=headers).json()["data"]
    path = f'{base}/{job["task_id"]}/runs/{job["run_id"]}'
    assert client.post(path + "/heartbeat", headers=headers, json={"token": job["token"], "secret": assistance_frame()}).status_code == 200
    assert client.post(path + "/assistance", headers=headers, json={"action": "resume", "frame_id": "a" * 32}).status_code == 404


def test_platform_session_machine_identity_is_derived_from_registry(machine):
    import fakeredis.aioredis

    from app.plugin.module_selection.platform_session.controller import SessionWorkerRouter
    client, _, _, _, headers = machine
    client.app.include_router(SessionWorkerRouter, prefix="/selection")
    client.app.state.redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    base = "/selection/platform-session-worker"
    assert client.post(base + "/poll", json={"platforms": ["1688"]}).status_code == 401
    assert client.post(base + "/poll", headers=headers, json={"platforms": ["1688"]}).status_code == 200
    assert client.get(base + "/state", headers=headers, params={"collector_id": "other", "platform": "1688"}).status_code == 403
    assert client.get(base + "/state", headers=headers, params={"collector_id": "fixture", "platform": "1688"}).status_code == 200


def test_assistance_deadline_does_not_extend_on_every_frame(research):
    from app.plugin.module_selection.research.assistance import AssistanceService

    client, _, _ = research
    cache = client.app.state.redis = AssistanceCache()
    job = create_claim(client)
    payload = {"token": job["token"], "secret": assistance_frame()}
    client.post(endpoint(job, "heartbeat"), json=payload)
    deadline_key = AssistanceService.keys(job["task_id"], job["run_id"])[2]
    original_deadline = cache.values[deadline_key]
    client.post(endpoint(job, "heartbeat"), json=payload)
    assert cache.values[deadline_key] == original_deadline
    cache.values[deadline_key] = "1"
    reply = client.post(endpoint(job, "heartbeat"), json=payload).json()["data"]["secret"]
    assert reply["action"] == "stop"


def test_research_timestamps_have_explicit_utc_timezone(research):
    client, _, _ = research
    created = client.post(BASE + "/create", json=FORM).json()["data"]
    instant = datetime.fromisoformat(created["created_time"].replace("Z", "+00:00"))
    assert instant.tzinfo is not None, "UTC 创建时间不能作为无时区文本返回"
    assert instant.utcoffset() == timedelta(0)
    job = client.post(BASE + "/claim").json()["data"]
    detail = client.get(f'{BASE}/detail/{job["task_id"]}').json()["data"]
    assert datetime.fromisoformat(detail["runs"][0]["created_time"].replace("Z", "+00:00")).tzinfo is not None


def result_body(job, **changes):
    now = datetime.now(UTC).isoformat()
    result = {"request": job["request"], "status": "completed", "started_at": now, "finished_at": now,
              "delivery_verified": True, "pages_collected": 1,
              "products": [{"asin": "A000000001", "title": "Sample", "url": "https://www.amazon.com/dp/A000000001",
                            "price": "12.30", "currency": "USD", "recent_purchase_raw": "Sample demand signal", "observed_at": now}]}
    result.update(changes)
    return {"token": job["token"], "result": result}


def endpoint(job, suffix="result"):
    return f"{BASE}/{job['task_id']}/runs/{job['run_id']}/{suffix}"


CURSOR_CAPABILITIES = {"protocol_version": 2, "features": ["search_cursor_v1"]}


def test_subplan_reads_legacy_cursor_without_sharing_it_with_another_keyword():
    from app.plugin.module_selection.research.plan import keyword_cursor, subplan_key

    legacy = {"1": {"keyword": "Alpha toys", "page": 8, "exhausted": True}}
    assert keyword_cursor(legacy, 1, "alpha toys")["page"] == 8
    assert keyword_cursor(legacy, 1, "beta toys") == {"keyword": "beta toys", "page": 1, "exhausted": False}
    assert subplan_key(1, "alpha  toys") == subplan_key(1, " ALPHA toys ")
    assert subplan_key(1, "alpha toys") != subplan_key(2, "alpha toys")


def test_category_multiple_keywords_remain_one_node_and_manual_choice(research):
    client, _, _ = research
    response = client.put("/selection/category/update/1", json={"name": "Sample category",
                          "search_keywords": [" alpha  toys ", "beta toys", "ALPHA TOYS"]})
    assert response.status_code == 200, response.text
    tree = client.get("/selection/category/tree").json()["data"]
    assert len(tree) == 1 and tree[0]["children"] == []
    assert tree[0]["search_keywords"] == ["alpha toys", "beta toys"] and tree[0]["search_keyword"] == "alpha toys"
    first = client.post(BASE + "/create", json={"category_id": 1}).json()["data"]
    assert first["request"]["keyword"] == "alpha toys"
    second = client.post(BASE + "/create", json={"category_id": 1, "keyword": "beta toys"}).json()["data"]
    assert second["request"]["keyword"] == "beta toys" and first["category_id"] == second["category_id"]
    assert client.get("/selection/category/tree").json()["data"][0]["search_keywords"] == ["alpha toys", "beta toys"]
    assert client.put("/selection/category/update/1", json={"name": "Sample category", "search_keywords": [""]}).status_code == 422
    assert client.put("/selection/category/update/1", json={"name": "Sample category", "search_keywords": ["x"], "search_keyword": "y"}).status_code == 422


def test_multi_keyword_subplans_independent_cursors_and_stable_identity(research):
    client, _, _ = research
    assert client.put("/selection/category/update/1", json={"name": "Sample category", "search_keywords": ["alpha", "beta"]}).status_code == 200
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    first = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert first["request"]["keyword"] == "alpha"
    assert client.post(endpoint(first), json=result_body(first, products=[], next_page=3, pages_collected=2)).status_code == 200
    second = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert second["request"]["keyword"] == "beta" and second["request"]["start_page"] == 1
    assert client.post(endpoint(second), json=result_body(second, products=[], next_page=2, search_exhausted=True)).status_code == 200
    progress = client.get(BASE + "/plan").json()["data"]
    assert len(progress["categories"]) == 1 and len(progress["subplans"]) == 2
    old_ids = {item["keyword"]: item["id"] for item in progress["subplans"]}
    assert client.put("/selection/category/update/1", json={"name": "Sample category", "search_keywords": ["BETA", "Alpha", "gamma"]}).status_code == 200
    progress = client.get(BASE + "/plan").json()["data"]
    children = {item["keyword"]: item for item in progress["subplans"]}
    assert children["Alpha"]["id"] == old_ids["alpha"] and children["Alpha"]["next_page"] == 3
    assert children["BETA"]["id"] == old_ids["beta"] and children["BETA"]["exhausted"]
    assert children["gamma"]["next_page"] == 1 and not children["gamma"]["exhausted"]
    assert progress["unique_products"] == 1 and progress["daily_target"] == 1000
    assert client.put("/selection/category/update/1", json={"name": "Sample category", "search_keywords": ["gamma"]}).status_code == 200
    third = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert third["request"]["keyword"] == "gamma"
    assert client.get(f'{BASE}/detail/{third["task_id"]}').json()["data"]["category_id"] == 1
    assert third["request"]["exclude_product_ids"] == ["A000000001"]


def test_multiple_keyword_csv_keeps_single_category_and_omitted_values(research):
    import csv
    import io
    import json

    client, _, _ = research
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["code", "name", "search_keywords"])
    writer.writerow(["sample", "Sample category", json.dumps(["alpha", "beta"])])
    content = output.getvalue()
    preview = client.post("/selection/category/import/preview", json={"csv_text": content}).json()["data"]
    assert preview["updated"] == 1 and preview["created"] == 0
    assert client.post("/selection/category/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    content = "code,name\nsample,Renamed fixture\n"
    preview = client.post("/selection/category/import/preview", json={"csv_text": content}).json()["data"]
    assert client.post("/selection/category/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    tree = client.get("/selection/category/tree").json()["data"]
    assert len(tree) == 1 and tree[0]["search_keywords"] == ["alpha", "beta"]
    template = client.get("/selection/category/template")
    assert template.status_code == 200 and "search_keywords" in template.text
    content = "code,name,search_keyword\nsample,Renamed fixture,legacy word\n"
    preview = client.post("/selection/category/import/preview", json={"csv_text": content}).json()["data"]
    assert client.post("/selection/category/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    assert client.get("/selection/category/tree").json()["data"][0]["search_keywords"] == ["legacy word"]


def enable_plan(client, **changes):
    # 先由人工任务回填默认关键词，与实际界面既有流程一致。
    client.post(BASE + "/create", json=FORM)
    config = {"revision": 0, "enabled": True, "daily_target": 1000, "category_ids": [1], **changes}
    response = client.put(BASE + "/plan", json=config)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_plan_manual_priority_shared_goal_and_legacy_worker(research):
    client, _, _ = research
    initial = client.get(BASE + "/plan").json()["data"]
    assert initial["daily_target"] == 1000 and not initial["enabled"] and initial["category_ids"] == []
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    enable_plan(client, daily_target=2)
    manual = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert client.get(f'{BASE}/detail/{manual["task_id"]}').json()["data"]["origin"] == "manual"
    body = result_body(manual)
    assert client.post(endpoint(manual), json=body).status_code == 200
    assert client.post(endpoint(manual), json=body).json()["data"]["replayed"]
    assert client.post(BASE + "/claim").json()["data"] is None  # 旧执行端不接自动任务。
    auto = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert auto["request"]["max_products"] == 1
    assert auto["request"]["exclude_product_ids"] == ["A000000001"]
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    manual_id = client.post(BASE + "/create", json=FORM).json()["data"]["id"]
    assert client.get(f'{BASE}/detail/{auto["task_id"]}').json()["data"]["status"] == "running"
    body = result_body(auto, next_page=1)
    body["result"]["products"][0].update(asin="A000000002", url="https://www.amazon.com/dp/A000000002")
    assert client.post(endpoint(auto), json=body).status_code == 200
    progress = client.get(BASE + "/plan").json()["data"]
    assert progress["unique_products"] == 2 and progress["raw_observations"] == 2 and progress["remaining"] == 0
    next_manual = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert next_manual["task_id"] == manual_id  # 达标后人工仍可执行。
    assert client.post(endpoint(next_manual), json=result_body(next_manual)).status_code == 200
    progress = client.get(BASE + "/plan").json()["data"]
    assert progress["unique_products"] == 2 and progress["duplicates"] == 1
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None


def test_dispatched_automatic_batch_rests_after_committed_result(research, monkeypatch):
    from unittest.mock import Mock

    from app.plugin.module_selection.category.crud import CategoryCRUD
    from app.plugin.module_selection.collector.dispatch import CAPABILITIES
    from app.plugin.module_selection.research import plan
    from app.plugin.module_selection.research.model import CollectionPlanModel
    from app.plugin.module_selection.research.service import ResearchService

    client, sessions, auth = research
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    choose_rest = Mock(return_value=600)
    monkeypatch.setattr(plan, "randint", choose_rest)

    async def scenario():
        async with sessions.begin() as db:
            job = await ResearchService(auth, db).claim(CAPABILITIES, dispatched=True)
        raw = result_body(job, next_page=2)["result"]
        raw["products"][0].update(asin="A000000002", url="https://www.amazon.com/dp/A000000002")
        result = CollectionResult.model_validate(raw)
        before = utcnow()
        async with sessions.begin() as db:
            await CategoryCRUD(db).lock()
            service = ResearchService(auth, db)
            run = await db.get(ResearchRunModel, job["run_id"])
            task = await service.task(job["task_id"])
            assert not (await service._save_result(task, run, result))["replayed"]
            assert (await service._save_result(task, run, result))["replayed"]

        async with sessions.begin() as db:
            saved = await db.get(CollectionPlanModel, 1)
            assert before + timedelta(minutes=10) <= saved.rest_until <= utcnow() + timedelta(minutes=10)
            assert await ResearchService(auth, db).claim(CAPABILITIES, dispatched=True) is None
            saved.rest_until = utcnow() - timedelta(seconds=1)
        async with sessions.begin() as db:
            next_job = await ResearchService(auth, db).claim(CAPABILITIES, dispatched=True)
            assert next_job["request"]["start_page"] == 2

    asyncio.run(scenario())
    choose_rest.assert_called_once_with(480, 720)


def test_plan_selected_categories_only_stale_config_and_pause(research):
    client, _, _ = research
    empty = {"revision": 0, "enabled": True, "daily_target": 1000, "category_ids": []}
    assert client.put(BASE + "/plan", json=empty).status_code == 400
    assert client.put(BASE + "/plan", json={**empty, "category_ids": [1]}).status_code == 400
    enable_plan(client)
    assert client.put(BASE + "/plan", json={**empty, "category_ids": [1]}).status_code == 409
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    other = client.post("/selection/category/create", json={
        "code": "unselected", "name": "Unselected fixture", "search_keyword": "other fixture",
    })
    assert other.status_code == 200, other.text
    automatic = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert automatic["request"]["keyword"] == FORM["keyword"]
    blocked = result_body(automatic, status="blocked", delivery_verified=False, products=[],
                          issues=[{"stage": "search", "code": "captcha", "message": "Fixture verification required"}])
    assert client.post(endpoint(automatic), json=blocked).status_code == 200
    progress = client.get(BASE + "/plan").json()["data"]
    assert progress["state"] == "paused" and progress["paused_reason"]
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    assert client.post(BASE + "/create", json=FORM).status_code == 200
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is not None


def test_plan_observation_day_delayed_upload_midnight_and_replay(research):
    from app.plugin.module_selection.research.plan import business_day

    client, _, _ = research
    job = create_claim(client)
    before = "2026-01-01T15:59:59+00:00"
    after = "2026-01-01T16:00:01+00:00"
    body = result_body(job, started_at=before, finished_at=after)
    product = body["result"]["products"][0]
    product["observed_at"] = before
    body["result"]["products"].append({**product, "asin": "A000000002", "url": "https://www.amazon.com/dp/A000000002", "observed_at": after})
    assert client.post(endpoint(job), json=body).status_code == 200
    assert client.post(endpoint(job), json=body).json()["data"]["replayed"]
    assert client.get(BASE + "/plan").json()["data"]["unique_products"] == 0  # 延迟回传不算今天。

    async def inspect_days():
        from sqlalchemy import select

        from app.plugin.module_selection.research.model import DailyProductModel

        async with research[1]() as db:
            rows = (await db.scalars(select(DailyProductModel).order_by(DailyProductModel.business_day))).all()
            assert [(str(row.business_day), row.observations) for row in rows] == [("2026-01-01", 1), ("2026-01-02", 1)]
    asyncio.run(inspect_days())
    assert str(business_day(datetime.fromisoformat(after))) == "2026-01-02"


def test_plan_cursor_round_robin_and_exhaustion(research):
    client, _, _ = research
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    first = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert client.post(endpoint(first), json=result_body(first, products=[], next_page=3, pages_collected=2)).status_code == 200
    second = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert second["request"]["start_page"] == 3
    assert client.post(endpoint(second), json=result_body(second, products=[], next_page=4, search_exhausted=True)).status_code == 200
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    assert client.get(BASE + "/plan").json()["data"]["state"] == "exhausted"


def test_plan_round_robin_does_not_expand_selection_and_single_dispatch(research):
    client, _, _ = research
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    child = client.post("/selection/category/create", json={"code": "child", "name": "Child fixture", "parent_id": 1,
                       "search_keyword": "child fixture"}).json()["data"]["id"]
    state = client.get(BASE + "/plan").json()["data"]
    assert state["category_ids"] == [1]
    assert state["categories"][0]["reason"] == "父类目不参与自动采集"
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    assert client.put(BASE + "/plan", json={"revision": state["revision"], "enabled": True,
                      "category_ids": [1, child], "daily_target": 1000}).status_code == 400
    sibling = client.post("/selection/category/create", json={"code": "sibling", "name": "Sibling fixture", "parent_id": 1,
                         "search_keyword": "sibling fixture"}).json()["data"]["id"]
    assert client.put(BASE + "/plan", json={"revision": state["revision"], "enabled": True,
                      "category_ids": [child, sibling], "daily_target": 1000}).status_code == 200

    async def concurrent_claims():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://fixture") as api_client:
            responses = await asyncio.gather(*[api_client.post(BASE + "/claim", json=CURSOR_CAPABILITIES) for _ in range(2)])
            assert all(response.status_code == 200 for response in responses)
            jobs = [response.json()["data"] for response in responses if response.json()["data"]]
            assert len(jobs) == 1
            return jobs[0]
    first = asyncio.run(concurrent_claims())
    assert first["request"]["keyword"] == "child fixture"
    assert client.post(endpoint(first), json=result_body(first, products=[], next_page=2)).status_code == 200
    second = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert second["request"]["keyword"] == "sibling fixture"


def test_task_result_retry_keeps_history_and_missing_fields(research):
    client, _, _ = research
    job = create_claim(client)
    assert client.post(BASE + "/claim").json()["data"] is None
    body = result_body(job, status="partial", issues=[{"stage": "detail", "code": "timeout", "message": "Sample timeout"}])
    assert client.post(endpoint(job), json=body).status_code == 200
    assert client.post(endpoint(job), json=body).json()["data"]["replayed"] is True
    body["result"]["products"][0]["price"] = "99.00"
    assert client.post(endpoint(job), json=body).status_code == 409
    assert client.post(f"{BASE}/retry/{job['task_id']}").status_code == 200
    next_job = client.post(BASE + "/claim").json()["data"]
    assert next_job["run_id"] != job["run_id"]
    detail = client.get(f"{BASE}/detail/{job['task_id']}").json()["data"]
    assert len(detail["runs"]) == 2
    assert detail["runs"][1]["result"]["products"][0]["price"] == "12.30"
    assert detail["runs"][1]["result"]["products"][0]["rating"] is None
    assert "token" not in str(detail)
    assert "lease_hash" not in str(detail)


def test_claim_respects_worker_source_and_market(research):
    client, _, _ = research
    client.post(BASE + "/create", json=FORM)
    assert client.post(BASE + "/claim", json={"protocol_version": 2, "sources": ["sellersprite"], "markets": ["amazon:US"]}).json()["data"] is None
    assert client.post(BASE + "/claim", json={"protocol_version": 2, "sources": ["amazon"], "markets": ["amazon:DE"]}).json()["data"] is None
    job = client.post(BASE + "/claim", json={"protocol_version": 2, "sources": ["amazon"], "markets": ["amazon:US"]}).json()["data"]
    assert job["platform"] == "amazon" and job["country"] == "US" and job["data_source"] == "amazon"


def test_legacy_persisted_payload_can_be_replayed_after_additive_schema_change(research):
    import hashlib
    import json

    from sqlalchemy import select

    client, sessions, _ = research
    job = create_claim(client)
    body = result_body(job)
    assert client.post(endpoint(job), json=body).status_code == 200

    async def downgrade_stored_payload():
        async with sessions.begin() as db:
            row = await db.scalar(select(ResearchRunModel).where(ResearchRunModel.id == job["run_id"]))
            legacy = dict(row.result)
            for field in ("protocol_version", "data_source", "engine"):
                legacy.pop(field, None)
            legacy["products"] = [{key: value for key, value in product.items() if key not in {
                "product_id", "data_source", "parser_version", "raw_fields", "field_sources", "metrics", "quality_flags",
            }} for product in legacy["products"]]
            row.result = legacy
            row.result_hash = hashlib.sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    asyncio.run(downgrade_stored_payload())
    assert client.post(endpoint(job), json=body).json()["data"]["replayed"] is True


def test_collector_refresh_delegates_to_existing_session_rotation(research, monkeypatch):
    from app.core.base_schema import JWTOutSchema
    from app.core.dependencies import redis_getter
    from app.modules.system.auth.service import LoginService

    client, _, auth = research
    auth.permissions = []
    fake_redis = object()
    client.app.dependency_overrides[redis_getter] = lambda: fake_redis
    refresh = AsyncMock(return_value=JWTOutSchema(access_token="fixture-access", refresh_token="fixture-refresh-new", expires_in=60))
    monkeypatch.setattr(LoginService, "refresh_token", refresh)
    response = client.post(BASE + "/token/refresh", json={"refresh_token": "fixture-refresh"})
    assert response.status_code == 200 and response.json()["data"]["access_token"] == "fixture-access"
    assert refresh.call_args.kwargs["redis"] is fake_redis
    assert refresh.call_args.kwargs["refresh_token"] == "fixture-refresh"
    assert client.post(BASE + "/token/refresh", json="fixture-refresh").status_code == 422


@pytest.mark.parametrize("change", [
    {"request": {**FORM, "keyword": "different"}},
    {"delivery_verified": False},
    {"finished_at": None},
    {"pages_collected": 3},
])
def test_result_rejects_mismatched_conditions(research, change):
    client, _, _ = research
    job = create_claim(client)
    if "request" in change:
        change["request"] = {**job["request"], "keyword": "different"}
    assert client.post(endpoint(job), json=result_body(job, **change)).status_code == 409
    assert client.get(f"{BASE}/detail/{job['task_id']}").json()["data"]["status"] == "running"


def test_expired_and_cancelled_runs_cannot_overwrite_new_attempt(research):
    client, sessions, _ = research
    job = create_claim(client)

    async def expire():
        async with sessions.begin() as db:
            await db.execute(update(ResearchRunModel).where(ResearchRunModel.id == job["run_id"]).values(
                lease_until=utcnow() - timedelta(seconds=1),
            ))
    asyncio.run(expire())
    assert client.post(endpoint(job, "heartbeat"), json={"token": job["token"]}).status_code == 409
    assert client.post(endpoint(job), json=result_body(job)).status_code == 409
    assert client.post(f"{BASE}/retry/{job['task_id']}").status_code == 200
    fresh = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(job), json=result_body(job)).status_code == 409
    assert client.post(f"{BASE}/cancel/{fresh['task_id']}").status_code == 200
    assert client.post(endpoint(fresh), json=result_body(fresh)).status_code == 409


def test_worker_identity_permission_and_team_visibility(research):
    client, _, auth = research
    job = create_claim(client)
    auth.user.id = 2
    # 团队共享不按任务创建人隔离，但领取凭据绑定执行账号。
    assert client.get(BASE + "/list", params={"page_no": 1, "page_size": 1}).json()["data"]["total"] == 1
    assert client.post(endpoint(job), json=result_body(job)).status_code == 409
    auth.permissions = []
    assert client.get(BASE + "/list").status_code == 403
    assert client.post(BASE + "/claim").status_code == 403


def test_search_pagination_and_input_validation(research):
    client, _, _ = research
    assert client.post(BASE + "/create", json={**FORM, "category_id": 0}).status_code == 422
    assert client.post(BASE + "/create", json={**FORM, "country": "DE"}).status_code == 422
    for direction in ("One", "Two"):
        category_id = client.post("/selection/category/create", json={"code": direction, "name": direction}).json()["data"]["id"]
        client.post(BASE + "/create", json={**FORM, "category_id": category_id})
    page = client.get(BASE + "/list", params={"page_no": 2, "page_size": 1}).json()["data"]
    assert page["total"] == 2 and len(page["items"]) == 1
    assert client.get(BASE + "/list", params={"keyword": "One"}).json()["data"]["total"] == 1
    assert client.get(BASE + "/list", params={"keyword": "%"}).json()["data"]["total"] == 0
    assert client.get(BASE + "/detail/999").status_code == 404


def test_menu_sync_is_idempotent(research):
    _, sessions, _ = research

    async def check():
        async with sessions.begin() as db:
            first = await sync_menu(db, [])
            second = await sync_menu(db, [])
            assert first == second and len(first) == 3
            with pytest.raises(ValueError):
                await sync_menu(db, ["NO_SUCH_FIXTURE_ROLE"])
    asyncio.run(check())


def test_duplicate_asin_rejected_and_heartbeat_renews(research):
    client, _, _ = research
    job = create_claim(client)
    assert client.post(f"{BASE}/retry/{job['task_id']}").status_code == 409
    assert client.post(endpoint(job, "heartbeat"), json={"token": job["token"]}).status_code == 200
    body = result_body(job)
    body["result"]["products"] *= 2
    assert client.post(endpoint(job), json=body).status_code == 409


def test_worker_to_api_round_trip(research, tmp_path, monkeypatch):
    client, _, _ = research
    task_id = client.post(BASE + "/create", json=FORM).json()["data"]["id"]

    async def collect_fixture(request, browser_path):
        return CollectionResult.model_validate(result_body({"token": "fixture", "request": request.model_dump()})["result"])
    monkeypatch.setattr(worker, "execute", AsyncMock(side_effect=collect_fixture))

    async def check():
        async with httpx.AsyncClient(base_url="http://fixture.invalid" + BASE + "/",
                                     transport=httpx.ASGITransport(app=client.app)) as api:
            assert await worker.run_once(api, tmp_path)
    asyncio.run(check())
    detail = client.get(f"{BASE}/detail/{task_id}").json()["data"]
    assert detail["status"] == "completed"
    assert detail["runs"][0]["result"]["products"][0]["asin"] == "A000000001"
    assert len(list(tmp_path.glob("*.json"))) == 1


CAT = "/selection/category"


def create_category(client, code, name, **fields):
    response = client.post(CAT + "/create", json={"code": code, "name": name, **fields})
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


def test_category_tree_task_selection_default_keyword_and_snapshot(research):
    client, _, _ = research
    root = create_category(client, "root", "Root", search_keyword="broad keyword")
    middle = create_category(client, "middle", "Middle", parent_id=root)
    leaf = create_category(client, "leaf", "Leaf", parent_id=middle, search_keyword="leaf keyword")
    task = client.post(BASE + "/create", json={"category_id": leaf}).json()["data"]
    assert task["request"]["keyword"] == "leaf keyword"
    assert [p["name"] for p in task["category_path"]] == ["Root", "Middle", "Leaf"]
    assert task["direction"] == "Leaf" and task["category_id"] == leaf
    assert client.post(BASE + "/create", json={"category_id": root}).status_code == 200
    assert client.post(BASE + "/create", json={"category_id": middle}).status_code == 400
    assert client.post(BASE + "/create", json={"category_id": 999, "keyword": "sample"}).status_code == 409
    assert client.post(BASE + "/create", json={"direction": "free text", "keyword": "sample"}).status_code == 422
    assert client.put(CAT + f"/update/{root}", json={"name": "Renamed root", "status": 1}).status_code == 200
    assert client.post(BASE + "/create", json={"category_id": leaf, "keyword": "sample"}).status_code == 409
    detail = client.get(BASE + f"/detail/{task['id']}").json()["data"]
    assert detail["category_path"][0]["name"] == "Root"
    tree = client.get(CAT + "/tree").json()["data"]
    root_node = next(node for node in tree if node["id"] == root)
    assert not root_node["children"][0]["children"][0]["selectable"]
    assert client.get(BASE + "/list", params={"category_id": leaf}).json()["data"]["total"] == 1


def test_category_cycles_duplicate_names_and_delete_guards(research):
    client, _, _ = research
    root = create_category(client, "root", "Root")
    leaf = create_category(client, "leaf", "Leaf", parent_id=root)
    assert client.put(CAT + f"/update/{root}", json={"name": "Root", "parent_id": leaf}).status_code == 400
    assert client.put(CAT + f"/update/{root}", json={"name": "Root", "parent_id": root}).status_code == 400
    assert client.post(CAT + "/create", json={"code": "duplicate", "name": " ROOT "}).status_code == 400
    assert client.post(CAT + "/create", json={"code": "ROOT", "name": "Different"}).status_code == 409
    create_category(client, "another_leaf", "Leaf")
    assert client.delete(CAT + f"/delete/{root}").status_code == 409
    assert client.post(BASE + "/create", json={"category_id": leaf, "keyword": "sample"}).status_code == 200
    assert client.delete(CAT + f"/delete/{leaf}").status_code == 409
    unused = create_category(client, "unused", "Unused")
    assert client.delete(CAT + f"/delete/{unused}").status_code == 200
    assert client.post(CAT + "/create", json={"code": "unused", "name": "Unused"}).status_code == 409
    assert client.put(CAT + f"/update/{root}", json={"name": "Root", "code": "changed"}).status_code == 422


def test_category_csv_reverse_order_and_idempotent_update(research):
    client, _, _ = research
    content = "\ufeffcode,name,parent_code,search_keyword,source,external_id\nleaf,Leaf,root,leaf keyword,amazon,123\nroot,Root,,,manual,\n"
    preview = client.post(CAT + "/import/preview", json={"csv_text": content}).json()["data"]
    assert preview["created"] == 2 and preview["updated"] == 0
    assert len(client.get(CAT + "/tree").json()["data"]) == 1  # 预览未写入。
    assert client.post(CAT + "/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    tree = client.get(CAT + "/tree").json()["data"]
    leaf = next(node for node in tree if node["code"] == "root")["children"][0]
    assert leaf["source"] == "amazon" and leaf["external_id"] == "123"
    preview = client.post(CAT + "/import/preview", json={"csv_text": content}).json()["data"]
    assert preview["created"] == 0 and preview["updated"] == 2
    assert client.post(CAT + "/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200


@pytest.mark.parametrize("content", [
    "code,name,parent_code\na,A,b\nb,B,a\n",
    "code,name,parent_code\na,A,missing\n",
    "code,name\na,A\na,Other\n",
    "code,name\na,A\nb,A\n",
    "code,name\na,A,extra\n",
    "code,code,name\na,b,A\n",
    "code,name,status\na,A,9\n",
    "code,name\n",
])
def test_category_csv_invalid_plan_is_atomic(research, content):
    client, _, _ = research
    response = client.post(CAT + "/import/preview", json={"csv_text": content})
    assert response.status_code == 400, response.text
    assert len(client.get(CAT + "/tree").json()["data"]) == 1


def test_category_import_stale_preview_and_swap_names(research):
    client, _, _ = research
    first = create_category(client, "first", "First")
    create_category(client, "second", "Second")
    content = "code,name\nfirst,Second\nsecond,First\n"
    preview = client.post(CAT + "/import/preview", json={"csv_text": content}).json()["data"]
    assert client.put(CAT + f"/update/{first}", json={"name": "Changed"}).status_code == 200
    assert client.post(CAT + "/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 409
    preview = client.post(CAT + "/import/preview", json={"csv_text": content}).json()["data"]
    assert client.post(CAT + "/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    names = {node["code"]: node["name"] for node in client.get(CAT + "/tree").json()["data"]}
    assert names["first"] == "Second" and names["second"] == "First"


def test_category_import_preserves_omitted_columns_and_requires_permission(research):
    client, _, auth = research
    root = create_category(client, "root", "Root")
    create_category(client, "leaf", "Leaf", parent_id=root, source="amazon", external_id="123", search_keyword="leaf keyword")
    content = "code,name\nleaf,Renamed\n"
    preview = client.post(CAT + "/import/preview", json={"csv_text": content}).json()["data"]
    assert client.post(CAT + "/import/apply", json={"csv_text": content, "preview_hash": preview["preview_hash"]}).status_code == 200
    root_node = next(node for node in client.get(CAT + "/tree").json()["data"] if node["id"] == root)
    assert root_node["children"][0]["name"] == "Renamed"
    assert root_node["children"][0]["search_keyword"] == "leaf keyword"
    assert root_node["children"][0]["source"] == "amazon"
    assert client.get(CAT + "/template").headers["content-type"].startswith("text/csv")
    auth.permissions = []
    assert client.get(CAT + "/tree").status_code == 403
    assert client.get(CAT + "/template").status_code == 403
    assert client.post(CAT + "/import/preview", json={"csv_text": content}).status_code == 403


def test_category_depth_limit_and_disabled_retry(research):
    client, _, _ = research
    content = "code,name,parent_code\n" + "\n".join(f"n{i},Node {i},{'n' + str(i-1) if i else ''}" for i in range(13))
    assert client.post(CAT + "/import/preview", json={"csv_text": content}).status_code == 400
    job = create_claim(client)
    assert client.post(endpoint(job), json=result_body(job)).status_code == 200
    assert client.put(CAT + "/update/1", json={"name": "Sample category", "status": 1}).status_code == 200
    assert client.post(f"{BASE}/retry/{job['task_id']}").status_code == 409


def test_first_task_keyword_becomes_category_default_without_overwriting_existing(research):
    client, _, _ = research
    category_id = create_category(client, "no_default", "No default")
    assert client.post(BASE + "/create", json={"category_id": category_id}).status_code == 400
    first = client.post(BASE + "/create", json={"category_id": category_id, "keyword": " first keyword "})
    assert first.status_code == 200
    tree = client.get(CAT + "/tree").json()["data"]
    assert next(node for node in tree if node["id"] == category_id)["search_keyword"] == "first keyword"
    second = client.post(BASE + "/create", json={"category_id": category_id})
    assert second.status_code == 200 and second.json()["data"]["request"]["keyword"] == "first keyword"
    override = client.post(BASE + "/create", json={"category_id": category_id, "keyword": "one-off keyword"})
    assert override.status_code == 200
    tree = client.get(CAT + "/tree").json()["data"]
    assert next(node for node in tree if node["id"] == category_id)["search_keyword"] == "first keyword"


def test_failed_task_creation_rolls_back_first_default_keyword(research, monkeypatch):
    from app.plugin.module_selection.research import service

    client, _, _ = research
    category_id = create_category(client, "rollback_default", "Rollback default")

    def fail_response(row):
        raise CustomException(msg="fixture response failure", status_code=409)
    monkeypatch.setattr(service, "task_dict", fail_response)
    response = client.post(BASE + "/create", json={"category_id": category_id, "keyword": "fixture keyword"})
    assert response.status_code == 409
    tree = client.get(CAT + "/tree").json()["data"]
    assert next(node for node in tree if node["id"] == category_id)["search_keyword"] is None
    assert client.get(BASE + "/list").json()["data"]["total"] == 0


WATCH_CAPABILITIES = {"protocol_version": 2, "features": ["search_cursor_v1", "product_watch_v1"]}


def save_fixture_watch(client, **changes):
    data = {"asin": "A000000001", "postal_code": "10001", "category_id": 1,
            "enabled": True, "interval_hours": 24, "revision": 0, **changes}
    response = client.put(BASE + "/watches", json=data)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_watch_identity_uses_latest_observation_for_its_postal_code(research):
    client, _, _ = research
    save_fixture_watch(client, enabled=False)
    save_fixture_watch(client, asin="A000000002", enabled=False)
    assert all(row["product"] is None for row in client.get(BASE + "/watches").json()["data"])
    for postal, title in [("10001", "Earlier"), ("10001", "Latest"), ("94301", "Other location")]:
        assert client.post(BASE + "/create", json={**FORM, "postal_code": postal}).status_code == 200
        job = client.post(BASE + "/claim").json()["data"]
        body = result_body(job)
        body["result"]["products"][0].update(title=title, image_url=f"https://m.media-amazon.com/images/{title.replace(' ', '-')}.jpg")
        assert client.post(endpoint(job), json=body).status_code == 200
    rows = client.get(BASE + "/watches").json()["data"]
    assert len(rows) == 2
    assert rows[0]["product"]["title"] == "Latest"
    assert rows[0]["product"]["image_url"] == "https://m.media-amazon.com/images/Latest.jpg"
    assert rows[0]["product"]["postal_code"] == "10001"
    assert rows[1]["product"] is None


def maintenance_seed(client, *, asin="A000000001", category_id=1, failed=False):
    assert client.post(BASE + "/create", json={**FORM, "category_id": category_id}).status_code == 200
    job = client.post(BASE + "/claim").json()["data"]
    body = result_body(job)
    product = body["result"]["products"][0]
    product.update(asin=asin, url=f"https://www.amazon.com/dp/{asin}", detail_status="failed" if failed else "completed")
    if failed:
        body["result"].update(status="partial", issues=[{"stage": "detail", "asin": asin, "code": "detail_failed", "message": "fixture failure"}])
    assert client.post(endpoint(job), json=body).status_code == 200


def maintenance_config(client, *, selected=None, **changes):
    assert client.put(BASE + "/plan", json={"revision": 0, "enabled": False, "category_ids": selected or [1]}).status_code == 200
    data = {"revision": 0, "enabled": True, "category_ids": selected or [1], **changes}
    response = client.put(BASE + "/maintenance", json=data)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_maintenance_enrolls_only_selected_classes_and_keeps_discovery_disabled(research):
    client, _, _ = research
    other = create_category(client, "other", "Other")
    maintenance_seed(client)
    maintenance_seed(client, asin="A000000002", category_id=other)
    config = maintenance_config(client)
    assert (config["focus_hours"], config["candidate_hours"], config["ordinary_hours"]) == (24, 168, 720)
    watches = client.get(BASE + "/watches").json()["data"]
    assert len(watches) == 1 and watches[0]["asin"] == "A000000001"
    assert watches[0]["tier"] == "ordinary" and watches[0]["managed"]
    assert client.get(BASE + "/plan").json()["data"]["state"] == "disabled"
    bad = client.put(BASE + "/maintenance", json={"revision": 1, "enabled": True, "category_ids": [other]})
    assert bad.status_code == 400
    assert client.put(BASE + "/maintenance/product", json={"asin": "A000000002", "category_id": other, "tier": "candidate", "revision": 0}).status_code == 400
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


def test_maintenance_tiers_share_one_queue_and_expose_real_success_time(research, monkeypatch):
    from app.plugin.module_selection.research import maintenance, products

    client, _, _ = research
    maintenance_seed(client)
    maintenance_config(client)
    watch = client.get(BASE + "/watches").json()["data"][0]
    response = client.put(BASE + "/maintenance/product", json={"asin": watch["asin"], "postal_code": "10001", "category_id": 1, "tier": "candidate", "revision": watch["revision"]})
    assert response.status_code == 200
    assert response.json()["data"]["interval_hours"] == 168
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert client.put(BASE + "/maintenance/product", json={"asin": watch["asin"], "category_id": 1, "tier": "focus", "revision": watch["revision"]}).status_code == 200
    clock = products.now() + timedelta(days=2)
    monkeypatch.setattr(products, "now", lambda: clock)
    monkeypatch.setattr(maintenance, "now", lambda: clock)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["request"]["target_asins"] == [watch["asin"]]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    assert client.put(BASE + "/maintenance/product", json={"asin": watch["asin"], "category_id": 1, "tier": "focus", "revision": watch["revision"] + 1, "retry_now": True}).status_code == 409
    page = client.get(BASE + "/products", params={"tier": "focus"}).json()["data"]
    assert page["total"] == 1 and page["items"][0]["maintenance"]["last_success_at"]
    assert page["items"][0]["maintenance"]["state"] == "running"


def test_maintenance_retries_are_bounded_and_do_not_refresh_success_timestamp(research, monkeypatch):
    from app.plugin.module_selection.research import maintenance, products

    client, _, _ = research
    maintenance_seed(client, failed=True)
    maintenance_config(client)
    for number in range(1, 5):
        job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
        assert job is not None
        task = client.get(f"{BASE}/detail/{job['task_id']}").json()["data"]
        assert task["origin"] == "maintenance"
        body = result_body(job, status="failed", products=[], issues=[{"stage": "detail", "code": "detail_failed", "message": "fixture failure"}])
        assert client.post(endpoint(job), json=body).status_code == 200
        assert client.post(endpoint(job), json=body).json()["data"]["replayed"]
        watch = client.get(BASE + "/watches").json()["data"][0]
        assert watch["retry_count"] == number and watch["last_success_at"] is None
        if number < 4:
            assert watch["paused_reason"] is None
            assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
            clock = datetime.fromisoformat(watch["next_due"].replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(seconds=1)
            monkeypatch.setattr(products, "now", lambda clock=clock: clock)
            monkeypatch.setattr(maintenance, "now", lambda clock=clock: clock)
    assert watch["paused_reason"] and "上限" in watch["paused_reason"]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    assert client.get(BASE + "/products").json()["data"]["items"][0]["maintenance"]["freshness"] == "unavailable"


def test_maintenance_human_verification_pauses_instead_of_blind_retry(research):
    client, _, _ = research
    maintenance_seed(client, failed=True)
    maintenance_config(client)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    body = result_body(job, status="blocked", products=[], issues=[{"stage": "browser", "code": "human_verification", "message": "fixture verification"}])
    assert client.post(endpoint(job), json=body).status_code == 200
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert "人工" in watch["paused_reason"] and watch["retry_count"] == 1
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


def test_maintenance_removing_category_stops_dispatch_without_deleting_history(research):
    client, _, _ = research
    other = create_category(client, "other", "Other")
    maintenance_seed(client, failed=True)
    maintenance_config(client, selected=[1, other])
    assert client.put(BASE + "/maintenance", json={"revision": 1, "enabled": True, "category_ids": [other]}).status_code == 200
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    assert client.get(BASE + "/products").json()["data"]["total"] == 1
    assert client.get(BASE + "/products").json()["data"]["items"][0]["maintenance"]["state"] == "out_of_scope"


def test_maintenance_rejects_stale_revision_and_invalid_frequency(research):
    client, _, _ = research
    maintenance_seed(client)
    maintenance_config(client)
    assert client.put(BASE + "/maintenance", json={"revision": 0, "category_ids": [1]}).status_code == 409
    assert client.put(BASE + "/maintenance", json={"revision": 1, "category_ids": [1], "focus_hours": 200, "candidate_hours": 24}).status_code == 422


def test_maintenance_expired_lease_enters_retry_and_rejects_late_result(research):
    from app.plugin.module_selection.research.model import ResearchRunModel

    client, sessions, _ = research
    maintenance_seed(client, failed=True)
    maintenance_config(client)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]

    async def expire():
        async with sessions.begin() as db:
            await db.execute(update(ResearchRunModel).where(ResearchRunModel.id == job["run_id"]).values(
                lease_until=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)))
    asyncio.run(expire())
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert watch["active_task_id"] is None and watch["retry_count"] == 1 and not watch["paused_reason"]
    assert "租约" in watch["last_error"]
    assert client.post(endpoint(job), json=result_body(job)).status_code == 409


def test_maintenance_successful_retry_keeps_old_failure_and_advances_update_time(research):
    client, _, _ = research
    maintenance_seed(client, failed=True)
    maintenance_config(client)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    body = result_body(job)
    body["result"]["products"][0]["detail_status"] = "completed"
    assert client.post(endpoint(job), json=body).status_code == 200
    page = client.get(BASE + "/products").json()["data"]["items"][0]
    assert page["detail_status"] == "completed"
    assert page["maintenance"]["freshness"] == "fresh" and page["maintenance"]["retry_count"] == 0
    history = client.get(BASE + "/products/A000000001/history").json()["data"]
    assert history["total"] == 2 and history["items"][1]["detail_status"] == "failed"


def test_maintenance_failure_does_not_refresh_previously_successful_data(research):
    client, _, _ = research
    maintenance_seed(client)
    maintenance_config(client)
    watch = client.get(BASE + "/watches").json()["data"][0]
    success = watch["last_success_at"]
    assert client.put(BASE + "/maintenance/product", json={"asin": watch["asin"], "category_id": 1, "tier": "ordinary", "revision": watch["revision"], "retry_now": True}).status_code == 200
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    body = result_body(job, status="failed", products=[], issues=[{"stage": "browser", "code": "http_429", "message": "fixture", "retry_after_seconds": 7200}])
    assert client.post(endpoint(job), json=body).status_code == 200
    current = client.get(BASE + "/watches").json()["data"][0]
    assert current["last_success_at"] == success
    next_due = datetime.fromisoformat(current["next_due"].replace("Z", "+00:00"))
    assert next_due > datetime.now(UTC) + timedelta(seconds=7190)


def test_maintenance_global_disable_stops_focus_and_managed_dispatch(research):
    client, _, _ = research
    save_fixture_watch(client)
    maintenance_config(client, enabled=False)
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert watch["maintenance"]["state"] == "disabled"


def test_maintenance_follows_removal_from_original_selected_categories(research):
    client, _, _ = research
    other = create_category(client, "other", "Other")
    maintenance_seed(client, failed=True)
    maintenance_config(client, selected=[1, other])
    assert client.put(BASE + "/plan", json={"revision": 1, "enabled": False, "category_ids": [other]}).status_code == 200
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    assert client.get(BASE + "/maintenance").json()["data"]["effective_category_ids"] == [other]


def test_shortened_watch_interval_dispatches_overdue_product_without_waiting_old_day(research, monkeypatch):
    from app.plugin.module_selection.research import products

    client, _, _ = research
    watch = save_fixture_watch(client)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    body = result_body(job)
    body["result"]["products"][0]["detail_status"] = "completed"
    assert client.post(endpoint(job), json=body).status_code == 200
    watch = client.get(BASE + "/watches").json()["data"][0]
    clock = products.now() + timedelta(hours=2)
    monkeypatch.setattr(products, "now", lambda: clock)
    saved = save_fixture_watch(client, revision=watch["revision"], interval_hours=1)
    assert saved["interval_hours"] == 1
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["request"]["target_asins"] == [watch["asin"]]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


def test_interval_edit_preserves_current_running_watch(research):
    client, _, _ = research
    save_fixture_watch(client)
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    current = client.get(BASE + "/watches").json()["data"][0]
    saved = save_fixture_watch(client, revision=current["revision"], interval_hours=1)
    assert saved["active_task_id"] == job["task_id"]
    assert saved["next_due"] == current["next_due"]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


@pytest.mark.parametrize("elapsed_minutes,next_hour", [(5, 1), (135, 3)])
def test_hourly_watch_keeps_schedule_and_skips_missed_periods(research, monkeypatch, elapsed_minutes, next_hour):
    from app.plugin.module_selection.research import products

    client, _, _ = research
    watch = save_fixture_watch(client, interval_hours=1)
    due = datetime.fromisoformat(watch["next_due"].replace("Z", "+00:00"))
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    clock = due + timedelta(minutes=elapsed_minutes)
    monkeypatch.setattr(products, "now", lambda: clock.replace(tzinfo=None))
    body = result_body(job)
    body["result"]["products"][0]["detail_status"] = "completed"
    assert client.post(endpoint(job), json=body).status_code == 200
    saved = client.get(BASE + "/watches").json()["data"][0]
    assert datetime.fromisoformat(saved["next_due"].replace("Z", "+00:00")) == due + timedelta(hours=next_hour)
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


def test_tracking_capability_pause_and_independent_statistics(research):
    client, _, _ = research
    watch = save_fixture_watch(client)
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["request"]["target_asins"] == [watch["asin"]]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    body = result_body(job)
    body["result"]["products"][0].update(detail_status="completed", review_count=25, rank_raw="#123 in Sample Category (See Top 100)")
    assert client.post(endpoint(job), json=body).status_code == 200
    assert client.post(endpoint(job), json=body).json()["data"]["replayed"]
    assert client.get(BASE + "/plan").json()["data"]["unique_products"] == 0
    history = client.get(BASE + "/products/A000000001/history").json()["data"]
    assert history["total"] == 1
    assert history["items"][0]["ranks"] == [{"rank": 123, "category": "Sample Category"}]
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert watch["active_task_id"] is None and watch["next_due"]
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None
    assert client.put(BASE + "/watches", json={**{k: watch[k] for k in (
        "asin", "postal_code", "category_id", "enabled", "interval_hours", "revision")}, "revision": 0}).status_code == 409


def test_tracking_disable_inflight_failure_and_manual_priority(research):
    client, _, _ = research
    save_fixture_watch(client)
    manual = client.post(BASE + "/create", json=FORM).json()["data"]
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["task_id"] == manual["id"]
    assert client.post(endpoint(job), json=result_body(job)).status_code == 200
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    save_fixture_watch(client, enabled=False, revision=1)
    response = client.post(endpoint(job), json=result_body(job, status="failed", products=[]))
    assert response.status_code == 200, response.text
    watch = client.get(BASE + "/watches").json()["data"][0]
    assert not watch["enabled"] and watch["paused_reason"] and watch["active_task_id"] is None
    assert client.post(BASE + "/retry/" + str(job["task_id"])).status_code == 409
    assert client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"] is None


def test_latest_observation_filters_history_and_late_delivery(research):
    client, _, _ = research
    for instant, price, count in [("2026-01-03T00:00:00+00:00", "20.00", 50),
                                 ("2026-01-01T00:00:00+00:00", "5.00", 60)]:
        job = create_claim(client)
        body = result_body(job)
        body["result"].update(started_at=instant, finished_at=instant)
        body["result"]["products"][0].update(observed_at=instant, price=price, review_count=count)
        assert client.post(endpoint(job), json=body).status_code == 200
    rows = client.get(BASE + "/products", params={"price_min": 10}).json()["data"]
    assert rows["total"] == 1 and rows["items"][0]["price"] == "20.00"
    assert client.get(BASE + "/products", params={"price_max": 10}).json()["data"]["total"] == 0
    assert client.get(BASE + "/products", params={"postal_code": "99999"}).json()["data"]["total"] == 0
    assert client.get(BASE + "/products", params={"category_id": 1, "keyword": "sample"}).json()["data"]["total"] == 1
    assert client.get(BASE + "/products", params={"keyword": "unknown"}).json()["data"]["total"] == 0
    history = client.get(BASE + "/products/A000000001/history", params={"page_size": 1}).json()["data"]
    assert history["total"] == 2 and history["has_next"] and history["items"][0]["review_count"] == 50
    older = client.get(BASE + "/products/A000000001/history", params={"page_no": 2, "page_size": 1}).json()["data"]
    assert older["items"][0]["review_count"] == 60
    save_fixture_watch(client)
    assert client.get(BASE + "/products", params={"watching": True}).json()["data"]["total"] == 1
    assert client.get(BASE + "/products", params={"watching": False}).json()["data"]["total"] == 0


def test_tracking_and_discovery_alternate(research):
    client, _, _ = research
    client.post(BASE + "/create", json=FORM)
    job = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(job), json=result_body(job)).status_code == 200
    assert client.put(BASE + "/plan", json={"revision": 0, "enabled": True, "daily_target": 100, "category_ids": [1]}).status_code == 200
    save_fixture_watch(client)
    save_fixture_watch(client, asin="A000000002")
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["request"]["target_asins"] == ["A000000001"]
    body = result_body(job)
    body["result"]["products"][0]["detail_status"] = "completed"
    assert client.post(endpoint(job), json=body).status_code == 200
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert not job["request"]["target_asins"]
    body = result_body(job, next_page=2)
    body["result"]["products"][0]["asin"] = "A000000003"
    body["result"]["products"][0]["url"] = "https://www.amazon.com/dp/A000000003"
    assert client.post(endpoint(job), json=body).status_code == 200
    job = client.post(BASE + "/claim", json=WATCH_CAPABILITIES).json()["data"]
    assert job["request"]["target_asins"] == ["A000000002"]


async def test_live_verification_alert_is_sent_once_per_window(monkeypatch, tmp_path):
    import asyncio
    from unittest.mock import AsyncMock

    from app.plugin.infra.integration.dingtalk_ai_notifications import AIGroupNotification
    from app.plugin.module_selection.collector import reliability
    from app.plugin.module_selection.research import assistance, assistance_notification
    from app.plugin.module_selection.research.assistance_schema import AssistanceFrame

    config = AIGroupNotification("fixture", ("fixture-app", "fixture-secret"))
    monkeypatch.setattr(reliability, "load_ai_notification_config", lambda: config)
    send = AsyncMock(return_value="fixture-receipt")
    monkeypatch.setattr(reliability, "send_ai_group_notice", send)
    service = assistance.AssistanceService(None, None, notification_cache())
    monkeypatch.setattr(service, "active", AsyncMock())

    async def publish(**frame):
        await service.publish(1, 2, AssistanceFrame.model_validate(frame))
        await asyncio.gather(*assistance_notification._pending_notifications)

    await publish(**{**assistance_frame(), "code": "delivery_unverified"})
    send.assert_not_awaited()
    await publish(**assistance_frame())
    await publish(**assistance_frame("b" * 32))
    await publish(state="closed", code="human_verification")
    send.assert_awaited_once()
    assert send.await_args.args[1] == config
    assert "任务 1，批次 2" in send.await_args.args[2]
    from unittest.mock import Mock

    later = assistance.time.time() + 2
    monkeypatch.setattr(assistance, "time", Mock(time=lambda: later))
    monkeypatch.setattr(assistance_notification, "time", Mock(time=lambda: later))
    await publish(**assistance_frame("c" * 32))
    await publish(**assistance_frame("d" * 32))
    assert send.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("collector_state", "ready_at", "expected"), [
    ("queued", 0, "collecting"),
    ("running", 0, "collecting"),
    ("running", 4102444800, "retry_waiting"),
    ("retry_waiting", 4102444800, "retry_waiting"),
    ("complete", 0, "collecting"),
    ("waiting_reopen", 0, "desktop"),
])
async def test_direct_batch_status_distinguishes_waiting_from_collection(monkeypatch, collector_state, ready_at, expected):
    from unittest.mock import AsyncMock

    from app.plugin.module_selection.research.assistance import AssistanceService

    service = AssistanceService(None, None, None)
    monkeypatch.setattr(service, "direct_call", AsyncMock(return_value={
        "state": collector_state, "ready_at": ready_at,
    }))
    status = await service.direct_status(132)
    assert status["state"] == expected
    if expected == "retry_waiting":
        assert status["resume_at"] == ready_at


@pytest.mark.parametrize("issue_code", ["detail_asin_missing", "human_verification"])
def test_automatic_plan_distinguishes_item_failure_from_verification(research, issue_code):
    client, _, _ = research
    created = client.post("/selection/category/create", json={
        "code": "second", "name": "Second fixture", "search_keyword": "second fixture",
    })
    assert created.status_code == 200, created.text
    second = created.json()["data"]["id"]
    enable_plan(client, category_ids=[1, second])
    manual = client.post(BASE + "/claim").json()["data"]
    initial = result_body(manual)
    initial["result"]["products"][0]["detail_status"] = "completed"
    assert client.post(endpoint(manual), json=initial).status_code == 200
    policy = client.put(BASE + "/maintenance", json={
        "revision": 0, "enabled": True, "category_ids": [1, second],
    })
    assert policy.status_code == 200, policy.text
    auto = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert auto["request"]["keyword"] == FORM["keyword"]
    asin = "A000000002"
    body = result_body(auto, status="partial", next_page=2, issues=[
        {"stage": "detail", "asin": asin, "code": issue_code, "message": "Fixture detail issue"},
    ])
    product = body["result"]["products"][0]
    product.update(asin=asin, url=f"https://www.amazon.com/dp/{asin}",
                   detail_status="failed" if issue_code == "detail_asin_missing" else "blocked")
    saved = client.post(endpoint(auto), json=body)
    assert saved.status_code == 200, saved.text
    plan = client.get(BASE + "/plan").json()["data"]
    assert plan["unique_products"] == 2
    cursor = next(p for p in plan["subplans"] if p["category_id"] == 1)
    next_auto = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    if issue_code == "human_verification":
        assert plan["state"] == "paused"
        assert cursor["next_page"] == 1
        assert next_auto is None
    else:
        assert plan["state"] == "waiting"
        assert cursor["next_page"] == 2
        assert next_auto["request"]["keyword"] == "second fixture"
        retry = client.post(BASE + "/claim", json={"features": ["product_watch_v1"]}).json()["data"]
        assert retry["request"]["target_asins"] == [asin]


def test_automatic_outbox_recovers_after_backend_outage(research, monkeypatch, tmp_path):
    import httpx

    from app.plugin.module_selection.collection.schema import CollectionResult
    from app.plugin.module_selection.collection.spool import Spool
    from app.plugin.module_selection.collection.worker import drain_pending, save_result
    from app.plugin.module_selection.research import service

    client, _, _ = research
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    job = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    body = result_body(job, next_page=2)
    body["result"]["products"][0].update(asin="A000000002", url="https://www.amazon.com/dp/A000000002")
    directory = tmp_path / "batches"
    spool = Spool(tmp_path / "private", "http://fixture", directory)
    name = spool.claim(job)
    result = CollectionResult.model_validate(body["result"])
    spool.finish(job["task_id"], job["run_id"], save_result(directory, result, name))

    online = False

    def transport(request):
        if not online:
            raise httpx.ConnectError("fixture backend offline", request=request)
        response = client.post(endpoint(job), content=request.content, headers={"Content-Type": "application/json"})
        return httpx.Response(response.status_code, json=response.json())

    async def drain():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(transport)) as http:
            return await drain_pending(http, spool)

    with pytest.raises(httpx.ConnectError):
        asyncio.run(drain())
    assert len(spool.rows("pending")) == 1
    corrected_clock = utcnow() + timedelta(minutes=12)
    monkeypatch.setattr(service, "utcnow", lambda: corrected_clock)
    online = True
    assert asyncio.run(drain())
    assert len(spool.rows("sent")) == 1
    assert client.post(endpoint(job), json=body).json()["data"]["replayed"]
    progress = client.get(BASE + "/plan").json()["data"]
    assert progress["unique_products"] == 2 and progress["raw_observations"] == 2
    following = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert following["task_id"] != job["task_id"]
    assert following["request"]["start_page"] == 2
    assert "A000000002" in following["request"]["exclude_product_ids"]


def test_automatic_expired_run_without_result_releases_only_unfinished_work(research, monkeypatch):
    from app.plugin.module_selection.research import service

    client, _, _ = research
    enable_plan(client)
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    old = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    retained = result_body(old, next_page=2)
    retained["result"]["products"][0].update(asin="A000000002", url="https://www.amazon.com/dp/A000000002")
    expired_clock = utcnow() + timedelta(minutes=12)
    monkeypatch.setattr(service, "utcnow", lambda: expired_clock)
    fresh = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert fresh["task_id"] != old["task_id"]
    assert fresh["request"]["start_page"] == old["request"]["start_page"]
    assert "A000000001" in fresh["request"]["exclude_product_ids"]
    assert client.post(endpoint(old), json=retained).status_code == 409
    old_detail = client.get(f'{BASE}/detail/{old["task_id"]}').json()["data"]
    assert old_detail["status"] == "failed" and old_detail["runs"][0]["status"] == "expired"
    assert client.get(BASE + "/plan").json()["data"]["paused_reason"] is None


@pytest.mark.parametrize("return_with_candidate", [True, False])
@pytest.mark.parametrize("use_ssh", [False, True])
def test_collector_rotation_revokes_only_after_new_key_claim_and_result(
    machine, tmp_path, monkeypatch, return_with_candidate, use_ssh,
):
    import json
    from subprocess import CompletedProcess

    from app.plugin.module_selection.collection.credential_receiver import respond
    from app.plugin.module_selection.collection.credentials import CollectorClient, read_credentials, write_credentials
    from app.plugin.module_selection.collector import rotation, rotation_ssh
    from app.plugin.module_selection.collector.rotation_evidence import result_key

    client, sessions, registry, old, old_headers = machine
    old["expires_at"] = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    unrelated = {**old, "id": "another_worker", "token_sha256": "b" * 64}
    write_credentials(registry, {"workers": [old, unrelated]})
    original = {
        "api_url": "http://fixture", "auth_type": "machine",
        "api_key": old_headers["Authorization"].split()[1],
    }
    credential_path = tmp_path / "collector" / "credentials.json"
    write_credentials(credential_path, original)
    remote = None
    if use_ssh:
        identity, known_hosts = tmp_path / "identity", tmp_path / "known_hosts"
        identity.touch()
        known_hosts.touch()
        remote = rotation_ssh.SshCredentialFile("collector@collector.test", identity, known_hosts)

        def send_over_ssh(command, *, input, capture_output, timeout, check):
            assert command[-1] == "selection-credential-v1"
            assert "StrictHostKeyChecking=yes" in command
            assert original["api_key"] not in " ".join(command)
            reply = respond(credential_path, json.loads(input))
            return CompletedProcess(command, 0, json.dumps(reply).encode(), b"")

        monkeypatch.setattr(rotation_ssh.subprocess, "run", send_over_ssh)
    from app.plugin.infra.integration.dingtalk_ai_notifications import AIGroupNotification

    cfg = AIGroupNotification("cid-fixture", ("fixture-app", "fixture-secret"))
    monkeypatch.setattr(rotation, "load_ai_notification_config", lambda **kwargs: cfg)
    sent = AsyncMock(return_value="fixture-receipt")
    monkeypatch.setattr(rotation, "send_ai_group_notice", sent)

    class EvidenceCache(AssistanceCache):
        async def set(self, key, value, ex=None, nx=False):
            if key.startswith("selection:credential-rotation:"):
                assert ex == 3600
                ex = 610
            return await super().set(key, value, ex=ex, nx=nx)

    redis = client.app.state.redis = EvidenceCache()
    monkeypatch.setattr(rotation, "async_db_session", sessions)
    assert client.post(BASE + "/create", json=FORM).status_code == 200
    base = "/selection/collector/"

    def transport(request):
        reply = client.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers),
        )
        return httpx.Response(reply.status_code, json=reply.json())

    async def run():
        # Client was already running when the deployment-side rotation started.
        async with CollectorClient(original["api_url"], "", credential_path, transport=httpx.MockTransport(transport)) as running:
            assert (await running.get("capabilities")).status_code == 200

            async def verify(rotation_id, user_id):
                candidate = read_credentials(credential_path, original["api_url"])
                assert candidate["api_key"] != original["api_key"]
                assert client.get(base + "capabilities", headers=old_headers).status_code == 200
                job_response = await running.post("claim", json={"protocol_version": 2})
                job_response.raise_for_status()
                job = job_response.json()["data"]
                relative = f'{job["task_id"]}/runs/{job["run_id"]}/result'
                result = result_body(job)
                if not return_with_candidate:
                    # A result returned using the old key is not proof for the candidate.
                    response = client.post(base + relative, headers=old_headers, json=result)
                    assert response.status_code == 200
                    assert await redis.get(result_key(rotation_id)) is None
                    return False
                response = await running.post(relative, json=result)
                response.raise_for_status()
                assert response.json()["data"]["status"] == "completed"
                return await rotation.wait_for_committed_result(redis, rotation_id, user_id)

            async def alert(stage, failure):
                await rotation.notify_rotation_failure(redis, "fixture", stage, failure)

            coordinator = rotation.Rotation(registry, credential_path, "fixture", remote=remote)
            outcome = await coordinator.run(verify, alert)
            assert not coordinator.journal.exists()
            assert (await running.get("capabilities")).status_code == 200
            return outcome

    outcome = asyncio.run(run())
    workers = json.loads(registry.read_text(encoding="utf-8"))["workers"]
    assert unrelated in workers
    assert not (credential_path.parent / ".fixture.rotation.private.json").exists()
    if return_with_candidate:
        assert outcome == "rotated"
        assert client.get(base + "capabilities", headers=old_headers).status_code == 401
        candidate = next(w for w in workers if w["id"] == old["id"])
        assert candidate["user_id"] == old["user_id"] and "rotation_id" not in candidate
        assert datetime.fromisoformat(candidate["expires_at"]) > datetime.fromisoformat(old["expires_at"])
        sent.assert_not_awaited()
    else:
        assert outcome == "failed"
        assert workers == [old, unrelated]
        assert read_credentials(credential_path, original["api_url"]) == original
        assert client.get(base + "capabilities", headers=old_headers).status_code == 200
        sent.assert_awaited_once()
        _, kwargs = sent.await_args
        assert not kwargs
        _, target, content = sent.await_args.args
        assert target == cfg
        assert "轮换失败" in content and "旧凭据有效期保持原值" in content
        assert original["api_key"] not in content


@pytest.mark.parametrize("commit_before_interruption", [False, True])
def test_collector_rotation_recovers_interrupted_switch(machine, tmp_path, commit_before_interruption):
    import json

    from app.plugin.module_selection.collection.credentials import read_credentials, write_credentials
    from app.plugin.module_selection.collector.rotation import Rotation

    client, _, registry, old, headers = machine
    now = datetime.now(UTC)
    old["expires_at"] = (now + timedelta(hours=2)).isoformat()
    write_credentials(registry, {"workers": [old]})
    credentials = tmp_path / "worker" / "credentials.json"
    original = {"api_url": "http://fixture", "auth_type": "machine",
                "api_key": headers["Authorization"].split()[1]}
    write_credentials(credentials, original)
    switch = Rotation(registry, credentials, old["id"])
    staged = switch.start_candidate(now, valid_days=7, wait_seconds=30)
    assert datetime.fromisoformat(staged["candidate"]["expires_at"]) == now + timedelta(seconds=90)
    if commit_before_interruption:
        switch.commit(staged)

    verify = AsyncMock()
    alert = AsyncMock()
    resumed = Rotation(registry, credentials, old["id"])
    outcome = asyncio.run(resumed.run(verify, alert))
    verify.assert_not_awaited()
    assert not resumed.journal.exists()
    remaining = json.loads(registry.read_text(encoding="utf-8"))["workers"]
    assert len(remaining) == 1
    response = client.get("/selection/collector/capabilities", headers=headers)
    if commit_before_interruption:
        assert outcome == "rotated" and response.status_code == 401
        assert remaining == [staged["committed"]]
        assert read_credentials(credentials, original["api_url"]) == staged["candidate_file"]
        alert.assert_not_awaited()
    else:
        assert outcome == "rolled_back" and response.status_code == 200
        assert remaining == [old]
        assert read_credentials(credentials, original["api_url"]) == original
        alert.assert_awaited_once()


def test_local_assistance_failure_does_not_pause_daily_plan(research, monkeypatch):
    from datetime import datetime, timedelta

    from app.plugin.module_selection.research import plan as module

    client, _, _ = research
    second = client.post("/selection/category/create", json={
        "code": "second", "name": "Second fixture", "search_keyword": "second fixture",
    }).json()["data"]["id"]
    enable_plan(client, category_ids=[1, second])
    manual = client.post(BASE + "/claim").json()["data"]
    assert client.post(endpoint(manual), json=result_body(manual)).status_code == 200
    first = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    body = result_body(first, status="blocked", issues=[
        {"stage": "market_context", "code": "human_verification", "message": "Fixture"},
    ])
    body["result"].update(
        products=[], assistance_requested=True, assistance_resolved=False, assistance_outcome="local_error",
    )
    saved = client.post(endpoint(first), json=body)
    assert saved.status_code == 200, saved.text
    plan = client.get(BASE + "/plan").json()["data"]
    assert plan["paused_reason"] is None
    assert next(p for p in plan["subplans"] if p["category_id"] == 1)["next_page"] == 1
    next_job = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert next_job["request"]["keyword"] == "second fixture"
    second_result = result_body(next_job, status="completed", search_exhausted=True, next_page=2)
    second_result["result"]["products"][0].update(asin="A000000002", url="https://www.amazon.com/dp/A000000002")
    submitted = client.post(endpoint(next_job), json=second_result)
    assert submitted.status_code == 200, submitted.text
    assert client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"] is None

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=301)

    monkeypatch.setattr(module, "datetime", Later)
    retried = client.post(BASE + "/claim", json=CURSOR_CAPABILITIES).json()["data"]
    assert retried["request"]["keyword"] == first["request"]["keyword"]
    assert retried["request"]["start_page"] == first["request"]["start_page"]
