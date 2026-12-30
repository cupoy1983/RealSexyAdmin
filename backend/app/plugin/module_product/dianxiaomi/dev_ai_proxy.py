"""Probe development proxies for the OpenAI listing endpoint."""

import asyncio
from time import monotonic

import httpx

_probe_cache: dict[str, tuple[float, bool]] = {}


def invalidate_proxy(proxy: str) -> None:
    _probe_cache.pop(proxy, None)


async def reaches_openai(proxy: str) -> bool:
    checked_at, reachable = _probe_cache.get(proxy, (float("-inf"), False))
    if monotonic() - checked_at < (15 if reachable else 3):
        return reachable
    try:
        async with asyncio.timeout(4), httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=3) as client:
            response = await client.get("https://api.openai.com/v1/models")
            # A credential-free request should reach the OpenAI API and be rejected as unauthenticated.
            body = response.json() if response.status_code == 401 else {}
            error = body.get("error") if isinstance(body, dict) else None
            message = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
            reachable = "missing" in message and ("authentication" in message or "api key" in message)
    except (TimeoutError, httpx.HTTPError, ValueError):
        reachable = False
    _probe_cache[proxy] = (monotonic(), reachable)
    return reachable
