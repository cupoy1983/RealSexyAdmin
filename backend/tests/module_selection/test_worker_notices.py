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
