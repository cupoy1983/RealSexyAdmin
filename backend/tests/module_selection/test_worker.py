import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from app.plugin.module_selection.collection import worker
from app.plugin.module_selection.collection.schema import CollectionRequest, CollectionResult


def test_worker_saves_before_upload_and_retries_same_payload(tmp_path, monkeypatch):
    captured = []
    attempts = 0
    request = CollectionRequest(keyword="sample")
    now = datetime.now(UTC)
    result = CollectionResult(request=request, status="completed", started_at=now, finished_at=now, delivery_verified=True)
    monkeypatch.setattr(worker, "execute", AsyncMock(return_value=result))
    monkeypatch.setattr(worker.asyncio, "sleep", AsyncMock())
    # 心跳在本测试中挂起，不进行真实等待或网络访问。
    async def beat(*args):
        await asyncio.Event().wait()
    monkeypatch.setattr(worker, "heartbeat", beat)

    def transport(req):
        nonlocal attempts
        if req.url.path.endswith("claim"):
            return httpx.Response(200, json={"code": 0, "data": {
                "task_id": 4, "run_id": 7, "token": "x" * 43, "request": request.model_dump(mode="json"),
            }})
        assert len(list(tmp_path.glob("*.json"))) == 1
        attempts += 1
        captured.append(json.loads(req.content))
        if attempts == 1:
            raise httpx.ReadTimeout("fixture timeout")
        return httpx.Response(200, json={"code": 0, "data": {"replayed": True}})

    async def check():
        async with httpx.AsyncClient(base_url="https://fixture.invalid/", transport=httpx.MockTransport(transport)) as client:
            assert await worker.run_once(client, tmp_path)
    asyncio.run(check())
    assert attempts == 2 and captured[0] == captured[1]
    assert json.loads(next(tmp_path.glob("*.json")).read_text()) == result.model_dump(mode="json")
    assert "token" not in next(tmp_path.glob("*.json")).read_text()


def test_no_job_does_not_open_browser(tmp_path, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(worker, "execute", execute)

    async def check():
        async with httpx.AsyncClient(base_url="https://fixture.invalid/", transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"code": 0, "data": None}),
        )) as client:
            assert not await worker.run_once(client, tmp_path)
    asyncio.run(check())
    execute.assert_not_called()


def test_upload_denied_keeps_observation_and_stops(tmp_path, monkeypatch):
    request = CollectionRequest(keyword="sample")
    result = CollectionResult(request=request, status="completed", pages_collected=1, finished_at=datetime.now(UTC))
    monkeypatch.setattr(worker, "execute", AsyncMock(return_value=result))

    def transport(req):
        if req.url.path.endswith("claim"):
            return httpx.Response(200, json={"code": 0, "data": {
                "task_id": 1, "run_id": 2, "token": "x" * 43, "request": request.model_dump(mode="json"),
            }})
        return httpx.Response(403)

    async def check():
        async with httpx.AsyncClient(base_url="https://fixture.invalid/", transport=httpx.MockTransport(transport)) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await worker.run_once(client, tmp_path)
    asyncio.run(check())
    assert len(list(tmp_path.glob("*.json"))) == 1
    assert not list(tmp_path.glob("*.tmp"))


def test_completed_collection_is_saved_if_heartbeat_fails_at_same_time(tmp_path, monkeypatch):
    request = CollectionRequest(keyword="sample")
    result = CollectionResult(request=request, status="completed", pages_collected=1, finished_at=datetime.now(UTC))
    monkeypatch.setattr(worker, "execute", AsyncMock(return_value=result))

    async def fail_heartbeat(*args):
        raise RuntimeError("fixture expired session")
    monkeypatch.setattr(worker, "heartbeat", fail_heartbeat)

    async def check():
        async with httpx.AsyncClient(base_url="https://fixture.invalid/", transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"code": 0, "data": {
                "task_id": 1, "run_id": 2, "token": "x" * 43, "request": request.model_dump(mode="json"),
            }}),
        )) as client:
            with pytest.raises(RuntimeError, match="expired session"):
                await worker.run_once(client, tmp_path)
    asyncio.run(check())
    assert len(list(tmp_path.glob("*.json"))) == 1
