"""Relay the current Collector display through its backend without a listening port."""

import asyncio
import base64
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


class DesktopWindowClosed(Exception):
    """The viewer closed or expired while its relay was still running."""


def desktop_url(root: str, path: str, window: str) -> str:
    endpoint = urlsplit(root)
    prefix = endpoint.path.rstrip("/")
    return urlunsplit(("wss" if endpoint.scheme == "https" else "ws", endpoint.netloc,
                       f"{prefix}/{path}/assistance/desktop/{window}/collector", "", ""))


async def exchange_frames(reader, writer, send, receive) -> None:
    async def read_display():
        while data := await reader.read(64 * 1024):
            await send(data)

    async def write_display():
        while True:
            data = await receive()
            if data:
                writer.write(data)
                await writer.drain()

    tasks = [asyncio.create_task(read_display()), asyncio.create_task(write_display())]
    try:
        async with asyncio.timeout(600):
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def relay_http(client, path, window, ticket, reader, writer) -> None:
    endpoint = f"{path}/assistance/desktop/{window}"

    async def packet(action, data=None):
        secret = {"action": action, "ticket": ticket}
        if data is not None:
            secret["data"] = base64.b64encode(data).decode("ascii")
        response = await client.post(endpoint, json={"secret": secret}, timeout=5)
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError("实时接管传输已关闭")
        return (payload.get("data") or {}).get("secret")

    async def send(data):
        await packet("send", data)

    async def receive():
        data = await packet("receive")
        return base64.b64decode(data, validate=True) if data else None

    try:
        await packet("open")
        await exchange_frames(reader, writer, send, receive)
    except DesktopWindowClosed:
        pass
    finally:
        with suppress(Exception):
            async with asyncio.timeout(2):
                await packet("close")


async def relay_websocket(client, path, window, ticket, reader, writer) -> None:
    from websockets.asyncio.client import connect

    url = desktop_url(str(client.base_url), path, window)
    async with connect(url, subprotocols=[ticket], proxy=None, open_timeout=8, close_timeout=1,
                       max_size=1024 * 1024, compression=None) as socket:
        async def receive():
            data = await socket.recv()
            if not isinstance(data, bytes):
                raise RuntimeError("实时接管帧格式无效")
            return data

        await exchange_frames(reader, writer, socket.send, receive)


async def relay_display(client, path: str, window: str, ticket: str) -> None:
    with tempfile.TemporaryDirectory(prefix="selection-vnc-") as directory:
        endpoint = str(Path(directory) / "rfb")
        process = await asyncio.create_subprocess_exec(
            "x11vnc", "-display", os.environ["DISPLAY"], "-unixsock", endpoint, "-rfbport", "0",
            "-no6", "-nopw", "-novncconnect", "-noremote", "-nosel", "-quiet",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(8):
                while not Path(endpoint).exists():
                    if process.returncode is not None:
                        raise RuntimeError("实时接管显示无法启动")
                    await asyncio.sleep(0.05)
                reader, writer = await asyncio.open_unix_connection(endpoint)
            try:
                relay = relay_http if client.machine_mode else relay_websocket
                await relay(client, path, window, ticket, reader, writer)
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError:
                    process.kill()
                    await process.wait()
