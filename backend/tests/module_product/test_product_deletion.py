"""商品A67／A68：远端停用后硬删本地，按本地同步副本最大编号取号。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.plugin.module_product.archive.service import ProductArchiveService


@pytest.mark.parametrize("codes,expected", [
    (["TEST001", "TEST003"], "TEST004"),
    (["TEST001", "TEST002"], "TEST003"),
    (["TEST001", "TEST002", "TEST003"], "TEST004"),
])
async def test_next_code_uses_synchronized_local_inventory(codes, expected):
    service = ProductArchiveService(None, AsyncMock(), None)
    service.db.scalars.return_value = SimpleNamespace(all=lambda: codes)
    with patch("app.plugin.module_product.archive.kuaimai_sync._fetch_all_items", AsyncMock()) as remote:
        assert await service._next_outer_id("TEST") == expected
    service.db.scalars.assert_awaited_once()
    remote.assert_not_awaited()


@pytest.mark.parametrize("remote_fails", [False, True])
def test_local_rows_deleted_only_after_remote_deactivation(test_client, remote_fails):
    from app.core.database import async_db_session
    from app.plugin.module_product.archive.kuaimai_writeback import writeback
    from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel, ItemSkuModel
    from app.plugin.module_product.mapping.model import SourceModel

    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=55501 if remote_fails else 55502, outer_id="DELETE-TEST" + str(remote_fails), title="测试")
            db.add(item)
            await db.flush()
            item_id, sys_id = item.id, item.sys_item_id
            db.add(ItemSkuModel(item_id=item_id, sku_outer_id=item.outer_id+"-01", properties_name="默认"))
            db.add(ItemSellerCatModel(item_id=item_id, seller_cat_cid=1, full_name_path="测试"))
            db.add(SourceModel(product_id="65432", source_url="https://detail.1688.com/offer/65432.html",
                               sys_item_id=sys_id, outer_id=item.outer_id, sku_links=[]))
            await db.flush()
            client = SimpleNamespace(get_item=AsyncMock(return_value={"sysItemId": sys_id}),
                add_or_update_item=AsyncMock(side_effect=RuntimeError("failed") if remote_fails else None))
            with patch("app.plugin.module_product.archive.kuaimai_writeback.KuaimaiClient", return_value=client):
                result = await writeback(SimpleNamespace(user=SimpleNamespace(id=7)), db, None, item_id, deactivate=True)
            assert result.success is (not remote_fails)
            assert (await db.scalar(select(ItemModel.id).where(ItemModel.id == item_id)) is not None) is remote_fails
            for model, condition in [
                (ItemSkuModel, ItemSkuModel.item_id == item_id),
                (ItemSellerCatModel, ItemSellerCatModel.item_id == item_id),
                (SourceModel, SourceModel.sys_item_id == sys_id),
            ]:
                assert (await db.scalar(select(model.id).where(condition)) is not None) is remote_fails
            # 仅测试库回滚，不遗留夹具。
            await db.rollback()
    asyncio.run(run())
