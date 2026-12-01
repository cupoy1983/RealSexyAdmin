"""发布取号到提交必须串行，避免 ERP upsert 覆盖同号商品。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.schema import ItemCreateSchema
from app.plugin.module_product.archive.service import ProductArchiveService
from tests.module_product.test_1688_mapping import Cache


def test_two_creates_cannot_pass_numbering_together(test_client):
    async def run():
        cache = Cache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def create(self, data):
            calls.append(data.title)
            entered.set()
            await release.wait()
            return {"outer_id": "TEST001"}
        data = ItemCreateSchema(seller_cat_cid=1, title="测试", skus=[{"properties_name": "默认"}])
        service = ProductArchiveService(SimpleNamespace(user=SimpleNamespace(id=1)), None, cache)
        with patch.object(ProductArchiveService, "_create", create):
            first = asyncio.create_task(service.create(data))
            await entered.wait()
            try:
                with pytest.raises(CustomException):
                    await asyncio.wait_for(service.create(data), timeout=1)
                assert len(calls) == 1
            finally:
                release.set()
                assert (await first)["outer_id"] == "TEST001"
        assert "product:archive:create" not in cache.values
    asyncio.run(run())
