"""商品A67／A68：远端停用后硬删本地，按本地同步副本最大编号取号。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.exceptions import CustomException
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


@pytest.mark.parametrize("remote_state", ["active", "write_failed", "deleted", "renamed", "unauthorized", "unknown"])
def test_local_rows_deleted_only_after_remote_deactivation_or_confirmed_deletion(test_client, remote_state):
    from app.core.database import async_db_session
    from app.plugin.module_product.archive.kuaimai_writeback import writeback
    from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel, ItemSkuModel
    from app.plugin.module_product.mapping.model import SourceModel

    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=55501, outer_id="DELETE-TEST", title="测试")
            db.add(item)
            await db.flush()
            item_id, sys_id = item.id, item.sys_item_id
            db.add(ItemSkuModel(item_id=item_id, sku_outer_id=item.outer_id+"-01", properties_name="默认"))
            db.add(ItemSellerCatModel(item_id=item_id, seller_cat_cid=1, full_name_path="测试"))
            db.add(SourceModel(product_id="65432", source_url="https://detail.1688.com/offer/65432.html",
                               sys_item_id=sys_id, outer_id=item.outer_id, sku_links=[]))
            await db.flush()
            remote = {"sysItemId": sys_id, "outerId": "NEW-CODE" if remote_state == "renamed" else item.outer_id}
            read_errors = {
                "deleted": CustomException(msg="快麦查询单个商品明细失败: [20110] 该商品不存在"),
                "unauthorized": CustomException(msg="快麦查询单个商品明细失败: [403] 授权失败（请求号 20110）"),
            }
            client = SimpleNamespace(
                get_item=AsyncMock(return_value=None if remote_state == "unknown" else remote,
                                   side_effect=read_errors.get(remote_state)),
                add_or_update_item=AsyncMock(side_effect=RuntimeError("failed") if remote_state == "write_failed" else None),
            )
            rejected = {"renamed": "编码已变更", "unauthorized": "授权失败", "unknown": "未能确认"}
            deleted = remote_state in ("active", "deleted")
            with patch("app.plugin.module_product.archive.kuaimai_writeback.KuaimaiClient", return_value=client):
                auth = SimpleNamespace(user=SimpleNamespace(id=7))
                if remote_state in rejected:
                    with pytest.raises(CustomException, match=rejected[remote_state]):
                        await writeback(auth, db, None, item_id, deactivate=True)
                else:
                    result = await writeback(auth, db, None, item_id, deactivate=True)
                    assert result.success is deleted
                    if remote_state == "deleted":
                        assert "快麦商品已删除" in result.msg
            client.get_item.assert_awaited_once_with(sys_item_id=sys_id)
            assert client.add_or_update_item.await_count == int(remote_state in ("active", "write_failed"))
            assert (await db.scalar(select(ItemModel.id).where(ItemModel.id == item_id)) is None) is deleted
            for model, condition in [
                (ItemSkuModel, ItemSkuModel.item_id == item_id),
                (ItemSellerCatModel, ItemSellerCatModel.item_id == item_id),
                (SourceModel, SourceModel.sys_item_id == sys_id),
            ]:
                assert (await db.scalar(select(model.id).where(condition)) is None) is deleted
            # 仅测试库回滚，不遗留夹具。
            await db.rollback()
    asyncio.run(run())
