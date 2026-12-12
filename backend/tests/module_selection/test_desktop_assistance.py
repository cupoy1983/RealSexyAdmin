import asyncio
from types import SimpleNamespace

from fakeredis.aioredis import FakeRedis
from fastapi import WebSocketDisconnect

from app.plugin.module_selection.collection.desktop import desktop_url
from app.plugin.module_selection.research.desktop import (
    active_key,
    collector_offer,
    offer,
    relay,
    update_if_current,
)


class TestPeer:
    __test__ = False

    def __init__(self, redis, protocol):
        self.scope = {"subprotocols": [protocol]}
        self.app = SimpleNamespace(state=SimpleNamespace(redis=redis))
        self.read = asyncio.Queue()
        self.written = asyncio.Queue()
        self.accepted = asyncio.Event()
        self.closed = None

    async def accept(self, subprotocol):
        assert subprotocol == self.scope["subprotocols"][0]
        self.accepted.set()

    async def receive_bytes(self):
        item = await self.read.get()
        if item is None:
            raise WebSocketDisconnect()
        return item

    async def send_bytes(self, data):
        await self.written.put(data)

    async def close(self, code=1000):
        self.closed = code


def test_collector_reuses_its_existing_private_api_prefix():
    assert desktop_url("https://worker.fixture/api/v1/selection/collector/", "1/runs/2", "window") == (
        "wss://worker.fixture/api/v1/selection/collector/1/runs/2/assistance/desktop/window"
    )
    assert desktop_url("https://legacy.fixture/api/v1/selection/research-task/", "1/runs/2", "window") == (
        "wss://legacy.fixture/api/v1/selection/research-task/1/runs/2/assistance/desktop/window/collector"
    )


async def test_batch_scoped_one_use_tickets_and_reconnect():
    async with FakeRedis(decode_responses=True) as redis, asyncio.timeout(5):
        first = await offer(redis, 1, 2)
        assert await collector_offer(redis, 1, 2) is None
        wrong = TestPeer(redis, first["ticket"])
        await relay(wrong, 1, 3, first["window"], "viewer")
        assert wrong.closed == 1008

        viewer = TestPeer(redis, first["ticket"])
        viewer_task = asyncio.create_task(relay(viewer, 1, 2, first["window"], "viewer"))
        await viewer.accepted.wait()
        duplicate = TestPeer(redis, first["ticket"])
        await relay(duplicate, 1, 2, first["window"], "viewer")
        assert duplicate.closed == 1008

        launcher = await collector_offer(redis, 1, 2)
        assert launcher["window"] == first["window"]
        assert await collector_offer(redis, 1, 2) is None
        collector = TestPeer(redis, launcher["ticket"])
        collector_task = asyncio.create_task(relay(collector, 1, 2, first["window"], "collector"))
        await collector.accepted.wait()
        await collector.read.put(b"RFB frame")
        await viewer.read.put(b"keyboard event")
        assert await viewer.written.get() == b"RFB frame"
        assert await collector.written.get() == b"keyboard event"

        # Model the same invalidation used when Redis expires the ten-minute window.
        await redis.delete(active_key(1, 2))
        await asyncio.gather(viewer_task, collector_task)
        second = await offer(redis, 1, 2)
        assert second["window"] != first["window"]
        assert not await update_if_current(redis, active_key(1, 2), first["window"])
        assert await redis.get(active_key(1, 2)) == second["window"]
