import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.plugin.module_selection.collector import reliability as relay


@pytest.mark.asyncio
async def test_retry_send_and_deduplicate(monkeypatch):
    pending = {}
    sent = {}
    lock = AsyncMock()
    lock.acquire.return_value = True
    redis = AsyncMock()
    redis.lock = Mock(return_value=lock)
    redis.exists.side_effect = lambda key: key in sent
    redis.zscore.side_effect = lambda key, member: pending.get(member)
    redis.set.side_effect = lambda key, value, **kwargs: sent.update({key: value})
    redis.zrem.side_effect = lambda key, member: pending.pop(member, None)

    def put(key, values, *, nx=False, xx=False):
        for member, due in values.items():
            if (not nx or member not in pending) and (not xx or member in pending):
                pending[member] = due

    redis.zadd.side_effect = put
    clock = Mock(return_value=1000)
    monkeypatch.setattr(relay, "time", Mock(time=clock))
    monkeypatch.setattr(relay, "load_ai_notification_config", lambda: object())
    send = AsyncMock(side_effect=[OSError("fixture"), "fixture-receipt"])
    monkeypatch.setattr(relay, "send_ai_group_notice", send)
    member = await relay.first_failure(redis, 7, 11, "http_503")
    await relay.deliver(redis, member)
    assert pending[member] == 1060
    await relay.first_failure(redis, 7, 11, "http_503")
    await relay.deliver(redis, member)
    assert send.await_count == 1
    clock.return_value = 1060
    await relay.deliver(redis, member)
    assert send.await_count == 2 and not pending
    await relay.first_failure(redis, 7, 11, "http_503")
    assert not pending


@pytest.mark.asyncio
async def test_offline_is_reported_once_and_recovery_follows_authenticated_poll(monkeypatch):
    saved = {}
    redis = AsyncMock()
    redis.get.side_effect = saved.get
    redis.exists.return_value = 0
    redis.delete.side_effect = lambda key: saved.pop(key)
    redis.set.side_effect = lambda key, value, nx=False: saved.setdefault(key, value) if nx else saved.update({key: value})
    await relay.monitor(redis, True, 1000)
    await relay.monitor(redis, True, 1599)
    redis.zadd.assert_not_awaited()
    await relay.monitor(redis, True, 1600)
    await relay.monitor(redis, True, 1700)
    assert redis.zadd.await_count == 1
    monkeypatch.setattr(relay, "time", Mock(time=lambda: 1720))
    await relay.record_alive(redis)
    await relay.monitor(redis, True, 1721)
    await relay.monitor(redis, True, 1722)
    events = [json.loads(next(iter(call.args[1])))[0] for call in redis.zadd.await_args_list]
    assert events == ["offline:1000", "online:1000"]


@pytest.mark.asyncio
async def test_assistance_notices_use_queue_and_ding_ack(monkeypatch):
    from app.plugin.module_selection.collection.schema import CollectionIssue, CollectionRequest, CollectionResult
    from app.plugin.module_selection.research.assistance_notification import queue_batch_issues

    redis = AsyncMock()
    redis.exists.return_value = False
    redis.zscore.return_value = 1
    lock = AsyncMock()
    lock.acquire.return_value = True
    redis.lock = Mock(return_value=lock)
    monkeypatch.setattr(relay, "load_ai_notification_config", lambda: object())
    send = AsyncMock(side_effect=["first-ack", "final-ack"])
    monkeypatch.setattr(relay, "send_ai_group_notice", send)
    result = CollectionResult(
        request=CollectionRequest(keyword="fixture"), status="blocked",
        assistance_requested=True, assistance_outcome="local_error",
        retry_reason="assistance_local_error",
        issues=[CollectionIssue(stage="market_context", code="human_verification", message="fixture")],
    )

    members = await queue_batch_issues(redis, 74, 78, result)
    assert [json.loads(member)[0] for member in members] == ["batch:74:78:assistance-error", "batch:74:78:final"]
    for member in members:
        await relay.deliver(redis, member)
    assert send.await_count == 2
    assert "协助故障" in send.await_args_list[0].args[2]
    assert "协助发生技术错误" in send.await_args_list[1].args[2]
    assert redis.set.await_count == 2
    assert redis.zrem.await_count == 2
