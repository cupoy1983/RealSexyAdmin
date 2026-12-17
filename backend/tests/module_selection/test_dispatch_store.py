import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from app.plugin.module_selection.collection.dispatch_api import handler
from app.plugin.module_selection.collection.dispatch_store import DispatchError, DispatchStore


def test_replay_and_single_execution_slot(tmp_path):
    store = DispatchStore(tmp_path)
    request = {"task_id": 1, "request": {"keyword": "fixture"}}
    assert store.submit("armbian", 1, request)["state"] == "queued"
    assert store.submit("armbian", 1, request)["state"] == "queued"
    with pytest.raises(DispatchError, match="batch_conflict"):
        store.submit("armbian", 1, {**request, "task_id": 2})
    store.submit("armbian", 2, request)
    with ThreadPoolExecutor(max_workers=2) as workers:
        claims = list(workers.map(store.claim, [0, 0]))
    batch = next(claim for claim in claims if claim)
    assert claims.count(None) == 1
    store.finish(1, batch["generation"], {"products": ["fixture"]})
    assert store.claim(0) is None
    store = DispatchStore(tmp_path)
    result = store.result("armbian", 1)
    with pytest.raises(DispatchError, match="batch_result_conflict"):
        store.acknowledge("armbian", 1, "wrong")
    for _ in range(2):
        assert store.acknowledge("armbian", 1, result["result_hash"])["state"] == "acknowledged"
    assert store.claim(0)["run_id"] == 2


def test_failed_batch_retains_progress_and_lets_next_batch_run(tmp_path):
    store = DispatchStore(tmp_path)
    store.submit("armbian", 1, {"task_id": 1})
    first = store.claim(0)
    progress = {"products": ["previous"]}
    store.checkpoint(1, first["generation"], "retry_waiting", progress, ready_at=30)
    with pytest.raises(DispatchError, match="batch_result_unavailable"):
        store.result("armbian", 1)
    store.submit("armbian", 2, {"task_id": 2})
    second = store.claim(30)
    assert second["run_id"] == 2
    store.finish(2, second["generation"], {"products": ["next"]})
    store.acknowledge("armbian", 2, store.result("armbian", 2)["result_hash"])
    assert store.claim(30) is None
    store.retry("armbian", 1, first["generation"], 30)
    retried = store.claim(30)
    assert (retried["run_id"], retried["progress"]) == (1, progress)
    with pytest.raises(DispatchError, match="stale_batch_attempt"):
        store.finish(1, first["generation"], {})


def test_reopen_after_restart_keeps_serial_slot_and_cooldown(tmp_path):
    store = DispatchStore(tmp_path)
    store.submit("armbian", 1, {"task_id": 1})
    first = store.claim(0)
    progress = {"page": "original", "retry_after": 720}
    store.checkpoint(1, first["generation"], "waiting_human", progress)
    store.submit("armbian", 2, {"task_id": 2})
    store = DispatchStore(tmp_path)
    store.recover()
    assert store.status("armbian", 1)["state"] == "waiting_reopen"
    assert store.claim(0) is None
    assert store.resume(0) is None
    store.request_reopen("armbian", 1)
    reopened = store.resume(0)
    assert (reopened["run_id"], reopened["progress"]) == (1, progress)
    assert store.resume(0) is None
    store.checkpoint(1, reopened["generation"], "cooldown", progress, ready_at=720)
    store = DispatchStore(tmp_path)
    store.recover()
    assert store.resume(719) is None
    assert store.claim(719) is None
    assert store.resume(720)["run_id"] == 1


def test_timeout_can_be_reopened_without_preempting_another_batch(tmp_path):
    store = DispatchStore(tmp_path)
    first = {"task_id": 1, "request": {"keyword": "fixture"}}
    store.submit("armbian", 1, first)
    batch = store.claim(0)
    progress = {"retry_reason": "navigation_timeout", "diagnostic_ref": "task-1/run-1/fixture",
                "partial_result": {"products": ["retained"]}}
    store.checkpoint(1, batch["generation"], "retry_waiting", progress, ready_at=300)
    store.submit("armbian", 2, {**first, "task_id": 2})
    next_batch = store.claim(0)
    with pytest.raises(DispatchError, match="collector_busy"):
        store.request_reopen("armbian", 1)
    assert store.status("armbian", 1)["state"] == "retry_waiting"
    store.finish(2, next_batch["generation"], {})
    store.acknowledge("armbian", 2, store.result("armbian", 2)["result_hash"])
    with pytest.raises(DispatchError, match="batch_not_found"):
        store.request_reopen("other", 1)
    assert store.request_reopen("armbian", 1)["state"] == "reopening"
    reopened = store.resume(0)
    assert reopened["run_id"] == 1
    assert reopened["progress"]["partial_result"] == progress["partial_result"]
    assert reopened["progress"]["diagnostic_ref"] == progress["diagnostic_ref"]
    assert reopened["progress"]["verification"]["code"] == "navigation_timeout"


def test_service_api_authentication_and_batch_ownership(tmp_path):
    store = DispatchStore(tmp_path)
    registry = tmp_path / "auth.json"
    tokens = {"armbian": "colsvc_" + "a" * 32, "other": "colsvc_" + "b" * 32}
    registry.write_text(json.dumps({"clients": [
        {"id": owner, "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "enabled": True}
        for owner, token in tokens.items()
    ]}), encoding="utf-8")
    from fakeredis import FakeRedis
    from app.plugin.module_selection.collection.diagnostic_cache import EVIDENCE_TTL, evidence_key

    redis = FakeRedis()
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(store, registry, diagnostics=tmp_path, redis=redis)) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                path = "/v1/selection/batches/1"
                request = {"task_id": 1, "request": {"keyword": "fixture"}}
                headers = {"Authorization": f"Bearer {tokens['armbian']}"}
                other = {"Authorization": f"Bearer {tokens['other']}"}
                assert client.get(path).status_code == 401
                assert client.put(path, json=request, headers=headers).json()["data"]["state"] == "queued"
                assert client.get(path, headers=other).status_code == 404
                scene = tmp_path / "task-1" / "run-1" / "20261217T140000-123456abcdef"
                scene.mkdir(parents=True)
                (scene / "metadata.json").write_text('{"code":"navigation_timeout","stage":"browser"}')
                (scene / "page.png").write_bytes(b"fixture")
                assert client.get(path + "/diagnostic", headers=other).status_code == 404
                evidence = client.get(path + "/diagnostic", headers=headers)
                assert evidence.headers["Cache-Control"] == "no-store"
                assert evidence.json()["data"]["image"] == "Zml4dHVyZQ=="

                assert client.put(path, json=request, headers=other).status_code == 409
                claim = store.claim(0)
                reference = "task-1/run-1/redis-20261217T140000-123456abcdef"
                key = evidence_key(1, 1, "navigation_timeout")
                redis.set(key, json.dumps({"metadata": {
                    "diagnostic_ref": reference, "stage": "browser", "captured_at": None,
                }, "image": "cG5n"}), ex=EVIDENCE_TTL)
                store.checkpoint(1, claim["generation"], "running", {"diagnostic_ref": reference})
                assert client.get(path + "/diagnostic", headers=headers).json()["data"]["reference"] == reference
                redis.expireat(key, 1)
                assert client.get(path + "/diagnostic", headers=headers).json()["data"] is None
                store.finish(1, claim["generation"], {"products": ["fixture"]})
                result = client.get(path + "/result", headers=headers).json()["data"]
                receipt = {"result_hash": result["result_hash"]}
                for _ in range(2):
                    assert client.post(path + "/ack", json=receipt, headers=headers).status_code == 200
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
async def test_desktop_reconnect_stays_with_same_batch_and_keeps_wait(tmp_path, monkeypatch):
    from app.plugin.module_selection.collection.dispatch_assistance import DispatchAssistance
    from app.plugin.module_selection.collection.dispatch_progress import DispatchProgress
    from app.plugin.module_selection.collection.schema import CollectionRequest

    store = DispatchStore(tmp_path)
    request = CollectionRequest(keyword="fixture")
    store.submit("armbian", 1, {})
    batch = store.claim(0)
    progress = DispatchProgress(store, batch, request)
    local = DispatchAssistance(progress)
    original = "https://www.amazon.com/dp/B000000001?language=en_US&token=fixture"
    assert local.begin_verification("captcha", original, original, 720) == 720
    assert store.status("armbian", 1)["progress"]["verification"]["url"] == original.split("&")[0]
    for window in ("1" * 32, "2" * 32):
        local.set_command("armbian", "desktop", window)
        offer = local.heartbeat({"secret": {"state": "desktop"}})
        await local.relay(window, {"ticket": offer["ticket"], "action": "open"})
        await local.viewer("armbian", window, "send", "eA==")
        assert await local.relay(window, {"ticket": offer["ticket"], "action": "receive"}) == "eA=="
        await local.viewer("armbian", window, "close", None)
        assert store.status("armbian", 1)["state"] == "waiting_human"

    first_check = local.set_command("armbian", "resume")
    first_id = first_check["check_id"]
    assert local.set_command("armbian", "resume") == first_check
    assert store.status("armbian", 1)["progress"]["verification_check"] == {"id": first_id, "state": "pending"}
    assert local.heartbeat({"secret": {"state": "desktop"}}) == {"action": "resume", "check_id": first_id}
    local.reject_verification(first_id, "请打开商品详情")
    assert store.status("armbian", 1)["progress"]["verification_check"] == {"id": first_id, "state": "rejected"}
    assert store.status("armbian", 1)["progress"]["verification_message"] == "请打开商品详情"
    next_id = local.set_command("armbian", "resume")["check_id"]
    assert next_id != first_id
    assert local.heartbeat({"secret": {"state": "desktop"}}) == {"action": "resume", "check_id": next_id}
    local.heartbeat({"secret": {"state": "cooldown", "resume_at": 720}})
    assert "verification_check" not in store.status("armbian", 1)["progress"]
    monkeypatch.setattr("app.plugin.module_selection.collection.dispatch_assistance.time.time", lambda: 719)
    with pytest.raises(DispatchError, match="cooldown_not_finished"):
        local.end_cooldown()
    monkeypatch.setattr("app.plugin.module_selection.collection.dispatch_assistance.time.time", lambda: 720)
    local.end_cooldown()
    local.observe_retry_after(900)
    assert store.status("armbian", 1)["state"] == "running"


@pytest.mark.asyncio
async def test_display_relay_treats_closed_window_as_normal_disconnect(tmp_path, monkeypatch):
    from app.plugin.module_selection.collection import desktop
    from app.plugin.module_selection.collection.dispatch_assistance import DispatchAssistance
    from app.plugin.module_selection.collection.dispatch_progress import DispatchProgress
    from app.plugin.module_selection.collection.schema import CollectionRequest

    store = DispatchStore(tmp_path)
    store.submit("armbian", 1, {})
    local = DispatchAssistance(DispatchProgress(store, store.claim(0), CollectionRequest(keyword="fixture")))
    url = "https://www.amazon.com/dp/B000000001"
    local.begin_verification("captcha", url, url, 0)
    identifier = "1" * 32
    local.set_command("armbian", "desktop", identifier)
    offer = local.heartbeat({"secret": {"state": "desktop", "message": "检查邮编", "desktop_failed": True}})

    async def close_then_read(reader, writer, send, receive):
        await local.viewer("armbian", identifier, "close", None)
        await receive()

    monkeypatch.setattr(desktop, "exchange_frames", close_then_read)
    await desktop.relay_http(local, "1/runs/1", identifier, offer["ticket"], None, None)
    local.heartbeat({"secret": {"state": "desktop", "message": "检查邮编"}})
    assert store.status("armbian", 1)["state"] == "waiting_human"
    assert store.status("armbian", 1)["progress"]["verification_message"] == "检查邮编"
    assert not store.status("armbian", 1)["progress"]["desktop_failed"]
