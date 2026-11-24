"""快麦客户端连接层重试单测（ADR-0046 决策 6）：只重试连接未建立的只读接口。"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_product.archive.kuaimai_sync import fetch_live_root_cats


@pytest.mark.asyncio
async def test_readonly_retries_connect_error_then_succeeds() -> None:
    """拉一级类目遇 ConnectError 重试 2 次内成功；请求未发出，业务不受影响。"""
    ok = {"success": True, "sellerCats": [{"cid": 1, "parentCid": 0, "name": "根"}]}
    with patch(
        "app.plugin.infra.integration.kuaimai_client.request_json",
        new_callable=AsyncMock,
        side_effect=[httpx.ConnectError("代理抽风"), httpx.ConnectError("又抽风"), ok],
    ) as mocked:
        from app.plugin.infra.integration import kuaimai_client as kc
        with patch.object(kc, "_CONNECT_RETRY_BASE", 0.01):
            roots = await fetch_live_root_cats(None)  # type: ignore[arg-type]
    assert roots == [{"cid": 1, "name": "根", "child_count": 0}]
    assert mocked.await_count == 3


@pytest.mark.asyncio
async def test_writeback_never_retries_connect_error() -> None:
    """写回接口即使连接失败也不重试，避免重复副作用。"""
    client = KuaimaiClient(None)  # type: ignore[arg-type]
    with patch(
        "app.plugin.infra.integration.kuaimai_client.request_json",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("代理抽风"),
    ) as mocked:
        with pytest.raises(httpx.ConnectError):
            await client.add_or_update_item({"outerId": "X001", "title": "测试"})
    assert mocked.await_count == 1


@pytest.mark.asyncio
async def test_readonly_exhausts_retries_then_raises() -> None:
    """只读重试耗尽（1 + 2 次）后照抛，不静默吞错。"""
    client = KuaimaiClient(None)  # type: ignore[arg-type]
    with patch(
        "app.plugin.infra.integration.kuaimai_client.request_json",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("代理持续抽风"),
    ) as mocked:
        from app.plugin.infra.integration import kuaimai_client as kc
        with patch.object(kc, "_CONNECT_RETRY_BASE", 0.01):
            with pytest.raises(httpx.ConnectError):
                await client.get_seller_cats()
    assert mocked.await_count == 3
