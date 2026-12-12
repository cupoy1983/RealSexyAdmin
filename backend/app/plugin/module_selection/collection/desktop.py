"""Relay the current Collector display through its backend without a listening port."""

import asyncio
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def desktop_url(root: str, path: str, window: str) -> str:
    endpoint = urlsplit(root)
    prefix = endpoint.path.rstrip("/")
    is_machine_path = prefix.endswith("/selection/collector")
    suffix = "" if is_machine_path else "/collector"
    return urlunsplit(("wss" if endpoint.scheme == "https" else "ws", endpoint.netloc,
                       f"{prefix}/{path}/assistance/desktop/{window}{suffix}", "", ""))


async def relay_display(root: str, path: str, window: str, ticket: str) -> None:
    from websockets.asyncio.client import connect

    url = desktop_url(root, path, window)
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
                async with connect(url, subprotocols=[ticket], proxy=None, open_timeout=8, close_timeout=1,
                                   max_size=1024 * 1024, compression=None) as socket:
                    async def read_display():
                        while data := await reader.read(64 * 1024):
                            await socket.send(data)

                    async def write_display():
                        async for data in socket:
                            if not isinstance(data, bytes):
                                raise RuntimeError("实时接管帧格式无效")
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
