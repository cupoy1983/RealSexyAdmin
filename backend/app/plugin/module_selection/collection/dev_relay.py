"""Private bridge relay for the explicitly enabled SSH development tunnel."""

import argparse
import asyncio
import ipaddress
from contextlib import suppress
from pathlib import Path


def private_bridge_address(value: str) -> str:
    address = ipaddress.ip_address(value)
    ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if address.version != 4 or not any(address in ipaddress.ip_network(item) for item in ranges):
        raise ValueError("Relay must bind an explicit private IPv4 bridge address")
    return str(address)


class Relay:
    def __init__(self, upstream_port: int, max_connections: int = 8, idle_timeout: float = 60):
        self.upstream_port = upstream_port
        self.max_connections = max_connections
        self.idle_timeout = idle_timeout
        self.active = 0

    async def pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while chunk := await asyncio.wait_for(reader.read(65536), self.idle_timeout):
            writer.write(chunk)
            await asyncio.wait_for(writer.drain(), self.idle_timeout)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.active >= self.max_connections:
            writer.close()
            return
        self.active += 1
        upstream = None
        tasks = []
        try:
            remote_reader, upstream = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", self.upstream_port), 5
            )
            tasks = [asyncio.create_task(self.pipe(reader, upstream)), asyncio.create_task(self.pipe(remote_reader, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for connection in (upstream, writer):
                if connection is not None:
                    connection.close()
                    with suppress(OSError):
                        await connection.wait_closed()
            self.active -= 1


async def serve(bind: str | None, listen_port: int, upstream_port: int, socket_path: Path | None = None) -> None:
    relay = Relay(upstream_port)
    if socket_path is not None:
        server = await asyncio.start_unix_server(relay.handle, str(socket_path))
        socket_path.chmod(0o660)
    else:
        server = await asyncio.start_server(relay.handle, private_bridge_address(bind), listen_port)
    print("Private development relay ready", flush=True)
    async with server:
        await server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--bind", type=private_bridge_address)
    destination.add_argument("--socket-path", type=Path)
    parser.add_argument("--listen-port", type=int, default=18003)
    parser.add_argument("--upstream-port", type=int, default=18002)
    options = parser.parse_args()
    asyncio.run(serve(options.bind, options.listen_port, options.upstream_port, options.socket_path))


if __name__ == "__main__":
    main()
