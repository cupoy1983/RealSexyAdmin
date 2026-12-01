"""同步网络异常返回明确业务提示，并由请求事务回滚部分写入。"""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.service import ProductArchiveService


@pytest.mark.parametrize("error,fragment", [
    (httpx.ReadTimeout(""), "同步快麦超时"),
    (httpx.ConnectError(""), "连接快麦失败"),
])
async def test_sync_network_errors_are_business_errors(error, fragment):
    service = ProductArchiveService(None, AsyncMock(), None)
    service.auto_fill_cat_prefixes = AsyncMock()
    with patch("app.plugin.module_product.archive.service.manual_sync", AsyncMock(side_effect=error)):
        with pytest.raises(CustomException, match=fragment):
            await service.sync(1)
    service.auto_fill_cat_prefixes.assert_not_awaited()


def test_sync_timeout_rolls_back_and_returns_actionable_message(test_client, auth_headers):
    from app.core.database import async_db_session
    from app.plugin.module_product.archive.model import ItemModel

    async def fail_after_write(auth, db, redis, root_cid):
        db.add(ItemModel(sys_item_id=76543, outer_id="SYNC-ROLLBACK-TEST", title="测试"))
        await db.flush()
        raise httpx.ReadTimeout("")

    with patch("app.plugin.module_product.archive.service.manual_sync", fail_after_write):
        response = test_client.post("/product/archive/manual-sync", json={"root_cid": 1}, headers=auth_headers)
    assert response.status_code == 504, response.text
    assert "同步快麦超时" in response.json()["msg"]

    async def check():
        async with async_db_session() as db:
            assert await db.scalar(select(ItemModel.id).where(ItemModel.outer_id == "SYNC-ROLLBACK-TEST")) is None
            await db.rollback()
    asyncio.run(check())
