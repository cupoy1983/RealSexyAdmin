"""Short-lived, batch-scoped RFB relay for a single human operator."""

import asyncio
import base64
import logging
import os
import re
import secrets
import time
from typing import Literal

import httpx
from fastapi import WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from redis.exceptions import WatchError

from ..collector.dispatch_client import BatchDispatchClient
from .assistance_schema import DesktopPacket
from .service import conflict

WINDOW_SECONDS = 600
TICKET_SECONDS = 30
TOKEN = re.compile(r"selection\.[a-f0-9]{64}")
WINDOW = re.compile(r"[a-f0-9]{32}")
Peer = Literal["viewer", "collector"]
logger = logging.getLogger(__name__)


def active_key(task_id: int, run_id: int) -> str:
    return f"selection:assistance:{task_id}:{run_id}:desktop"


async def revoke(redis: Redis, task_id: int, run_id: int) -> None:
    await redis.delete(active_key(task_id, run_id))


async def offer(redis: Redis, task_id: int, run_id: int, *, http_transport: bool = False, direct: bool = False) -> dict:
    active = active_key(task_id, run_id)
    window = secrets.token_hex(16)
    viewer = f"selection.{secrets.token_hex(32)}"
    collector = f"selection.{secrets.token_hex(32)}"
    if not await redis.set(active, window, ex=TICKET_SECONDS, nx=True):
        raise conflict("已有接管窗口，请先关闭当前窗口后重试")
    try:
        async with redis.pipeline() as transaction:
            transaction.set(f"{active}:{window}:viewer", viewer, ex=TICKET_SECONDS)
            if direct:
                transaction.set(f"{active}:{window}:direct", "1", ex=TICKET_SECONDS)
            elif http_transport:
                transaction.set(f"{active}:{window}:http", collector, ex=WINDOW_SECONDS + TICKET_SECONDS)
            else:
                transaction.set(f"{active}:{window}:collector", collector, ex=TICKET_SECONDS)
            if not direct:
                transaction.set(f"{active}:{window}:launch", collector, ex=TICKET_SECONDS)
            await transaction.execute()
    except Exception:
        await update_if_current(redis, active, window)
        raise
    return {"window": window, "ticket": viewer}


async def collector_offer(redis: Redis, task_id: int, run_id: int) -> dict | None:
    active = active_key(task_id, run_id)
    window = await redis.get(active)
    if window and await redis.get(f"{active}:{window}:ready"):
        ticket = await redis.getdel(f"{active}:{window}:launch")
        if ticket:
            return {"action": "desktop", "window": window, "ticket": ticket}
    return None


async def update_if_current(redis: Redis, key: str, expected: str, *, ttl: int | None = None) -> bool:
    async with redis.pipeline() as transaction:
        try:
            await transaction.watch(key)
            if await transaction.get(key) != expected:
                return False
            transaction.multi()
            if ttl is None:
                transaction.delete(key)
            else:
                transaction.expire(key, ttl)
            updated, = await transaction.execute()
            return bool(updated)
        except WatchError:
            return False


async def exchange_http(redis: Redis, task_id: int, run_id: int, window: str, packet: DesktopPacket) -> str | None:
    active = active_key(task_id, run_id)
    if not WINDOW.fullmatch(window) or await redis.get(active) != window:
        raise conflict("实时接管窗口已关闭")
    channel = f"{active}:{window}"
    ticket = await redis.get(f"{channel}:http")
    if not ticket or not secrets.compare_digest(ticket, packet.ticket):
        raise conflict("实时接管窗口授权无效")
    if packet.action == "open":
        if not await redis.set(f"{channel}:connected", "1", ex=WINDOW_SECONDS, nx=True):
            raise conflict("实时接管窗口已连接")
    elif packet.action == "close":
        await update_if_current(redis, active, window)
    elif not await redis.get(f"{channel}:connected"):
        raise conflict("实时接管尚未连接")
    elif packet.action == "receive":
        message = await redis.blpop(f"{channel}:input", timeout=1)
        if message and await redis.get(active) == window:
            return message[1]
    else:
        try:
            data = base64.b64decode(packet.data or "", validate=True)
        except ValueError:
            raise conflict("实时接管帧编码无效") from None
        if not data or len(data) > 64 * 1024:
            raise conflict("实时接管帧长度无效")
        if not await redis.publish(f"{channel}:viewer", packet.data):
            raise conflict("实时接管客户端已断开")
    return None


async def relay_direct(socket, redis, active, run_id, window, protocol):
    if not await update_if_current(redis, active, window, ttl=WINDOW_SECONDS):
        await socket.close(code=1008)
        return
    await socket.accept(subprotocol=protocol)
    phase = "collector_connection"
    try:
        async with (
            asyncio.timeout(WINDOW_SECONDS),
            BatchDispatchClient.from_file(os.environ["SELECTION_DISPATCH_CREDENTIALS_FILE"]) as client,
        ):
            ready = asyncio.Event()
            requested = False

            async def receive_display():
                nonlocal requested, phase
                async with asyncio.timeout(75) as startup:
                    state = (await client.status(run_id))["state"]
                    if state == "waiting_reopen":
                        await client.reopen(run_id)
                    phase = "waiting_for_browser"
                    while await redis.get(active) == window:
                        if (await client.status(run_id))["state"] == "waiting_human":
                            requested = True
                            await client.desktop_command(run_id, "desktop", window)
                            ready.set()
                            phase = "waiting_for_display"
                            break
                        await asyncio.sleep(1)
                    else:
                        return
                    while await redis.get(active) == window:
                        packet = await client.desktop_frame(run_id, window, "receive")
                        if packet["frame"]:
                            await socket.send_bytes(base64.b64decode(packet["frame"], validate=True))
                            if startup.when() is not None:
                                phase = "display_transfer"
                                startup.reschedule(None)

            async def send_input():
                while await redis.get(active) == window:
                    data = await socket.receive_bytes()
                    if len(data) > 1024 * 1024:
                        break
                    await ready.wait()
                    for start in range(0, len(data), 65536):
                        frame = base64.b64encode(data[start:start + 65536]).decode("ascii")
                        await client.desktop_frame(run_id, window, "send", frame)

            tasks = [asyncio.create_task(receive_display()), asyncio.create_task(send_input())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if requested:
                    try:
                        await client.desktop_frame(run_id, window, "close")
                    except httpx.HTTPError:
                        pass
    except WebSocketDisconnect:
        pass
    except (TimeoutError, httpx.HTTPError, OSError, KeyError, RuntimeError, ValueError) as error:
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        logger.warning("选品实时接管异常，批次 %s，阶段 %s，异常 %s，HTTP 状态 %s",
                       run_id, phase, type(error).__name__, status)
    finally:
        await update_if_current(redis, active, window)
        try:
            await socket.close()
        except RuntimeError:
            pass


async def relay(socket: WebSocket, task_id: int, run_id: int, window: str, peer: Peer) -> None:
    """Pair the authenticated viewer and Collector across backend processes."""
    redis: Redis = socket.app.state.redis
    active = active_key(task_id, run_id)
    protocol = next((p for p in socket.scope.get("subprotocols", []) if TOKEN.fullmatch(p)), "")
    if not protocol or not WINDOW.fullmatch(window) or await redis.get(active) != window:
        await socket.close(code=1008)
        return
    ticket = await update_if_current(redis, f"{active}:{window}:{peer}", protocol)
    if not ticket:
        await socket.close(code=1008)
        return

    channel = f"{active}:{window}"
    if peer == "viewer" and await redis.exists(f"{channel}:direct"):
        await relay_direct(socket, redis, active, run_id, window, protocol)
        return
    http_transport = peer == "viewer" and bool(await redis.exists(f"{channel}:http"))
    other = "viewer" if peer == "collector" else "collector"
    incoming, outgoing = f"{channel}:{peer}", f"{channel}:{other}"
    async with redis.pubsub() as stream:
        await stream.subscribe(incoming)
        # The viewer needs its subscription ready before the Collector sends the RFB greeting.
        await stream.get_message(timeout=5)
        if peer == "viewer":
            extended = await update_if_current(redis, active, window, ttl=WINDOW_SECONDS)
            if not extended:
                await socket.close(code=1008)
                return
        await socket.accept(subprotocol=protocol)
        opened = time.monotonic()
        await redis.set(f"{channel}:{'ready' if peer == 'viewer' else 'connected'}", "1", ex=WINDOW_SECONDS)

        async def from_peer() -> None:
            while await redis.get(active) == window:
                if peer == "viewer" and time.monotonic() - opened > TICKET_SECONDS:
                    if not await redis.get(f"{channel}:connected"):
                        return
                message = await stream.get_message(ignore_subscribe_messages=True, timeout=0.5)
                if message is not None:
                    if await redis.get(active) != window:
                        return
                    await socket.send_bytes(base64.b64decode(message["data"], validate=True))

        async def to_peer() -> None:
            while True:
                data = await socket.receive_bytes()
                if len(data) > 1024 * 1024 or await redis.get(active) != window:
                    return
                encoded = base64.b64encode(data)
                if http_transport:
                    queue = f"{channel}:input"
                    if await redis.llen(queue) >= 128:
                        return
                    async with redis.pipeline() as transaction:
                        transaction.rpush(queue, encoded)
                        transaction.expire(queue, TICKET_SECONDS)
                        await transaction.execute()
                elif not await redis.publish(outgoing, encoded):
                    return

        tasks = [asyncio.create_task(from_peer()), asyncio.create_task(to_peer())]
        try:
            async with asyncio.timeout(WINDOW_SECONDS):
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        except (WebSocketDisconnect, TimeoutError, RuntimeError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await update_if_current(redis, active, window)
            try:
                await socket.close()
            except RuntimeError:
                pass
