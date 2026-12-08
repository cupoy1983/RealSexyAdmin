import asyncio

import pytest

from app.plugin.module_selection.collection.credentials import CollectorClient
from app.plugin.module_selection.collection.dev_relay import Relay, private_bridge_address
from app.plugin.module_selection.collection.worker import validate_api_root


def test_tunnel_exception_requires_explicit_flag_and_fixed_alias():
    root = "http://selection-dev-relay:18003/api/v1"
    with pytest.raises(ValueError):
        validate_api_root(root)
    assert validate_api_root(root, dev_tunnel=True) == root
    for host in ("192.168.1.1", "8.8.8.8", "example.invalid"):
        with pytest.raises(ValueError):
            validate_api_root(f"http://{host}/api/v1", dev_tunnel=True)


def test_socket_transport_cannot_be_attached_to_other_backend():
    with pytest.raises(ValueError, match="专用隧道"):
        CollectorClient("https://example.invalid/api/v1", "fixture-token", dev_socket="/fixture/api.sock")


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "8.8.8.8", "::", "::1"])
def test_relay_rejects_non_bridge_listeners(address):
    with pytest.raises(ValueError):
        private_bridge_address(address)


def test_relay_preserves_http_bytes_without_logging_credentials():
    async def scenario():
        expected = b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        received = []

        async def backend(reader, writer):
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(expected)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        upstream = await asyncio.start_server(backend, "127.0.0.1", 0)
        relay = Relay(upstream.sockets[0].getsockname()[1])
        listener = await asyncio.start_server(relay.handle, "127.0.0.1", 0)
        async with upstream, listener:
            reader, writer = await asyncio.open_connection("127.0.0.1", listener.sockets[0].getsockname()[1])
            request = b"GET /api/v1/selection/research-task/capabilities HTTP/1.1\r\nHost: fixture\r\n\r\n"
            writer.write(request)
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 5) == expected
            assert received == [request]
            writer.close()
            await writer.wait_closed()

    asyncio.run(scenario())
