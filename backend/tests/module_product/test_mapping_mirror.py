"""本地副本的完整性、查询边界与写后单次回读。"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.module_product.mapping import mirror
from app.plugin.module_product.mapping.model import MirrorModel, MirrorStateModel
from tests.module_product.test_1688_mapping import Cache


def record(**extra):
    return {"id": "101", "productId": "12345", "specId": "red", "specName": "红", **extra}


def test_whitelist_and_platform_agreement_price():
    value = mirror.clean(record(priceImport=8.5, platformTitle="不保存", platformSupplierName="不保存", companyId=1, price=3))
    assert not {"platformTitle", "platformSupplierName", "companyId", "price"} & value.keys()
    assert mirror.public(value, 0)["agreement_price"] == 8.5


async def test_local_page_counts_distinct_erp_products_without_cli():
    values = [record(sysItemId="11"), record(id="102", sysItemId="11"), record(id="103", sysItemId="22")]
    with patch.object(mirror, "rows", AsyncMock(return_value=values)), patch.object(cli, "call", AsyncMock()) as remote:
        result = await mirror.page()
    assert result["total"] == 3
    assert [r["target_count"] for r in result["items"]] == [2, 2, 2]
    remote.assert_not_awaited()


async def test_fresh_snapshot_skips_cli_and_lock():
    with patch.object(mirror, "status", AsyncMock(return_value={"ready": True, "stale": False})), patch.object(cli, "call", AsyncMock()) as remote:
        assert await mirror.sync(None) == {"ready": True, "stale": False}
    remote.assert_not_awaited()


async def test_release_deleted_mapping_preserves_other_targets():
    removed = record(sysItemId="11")
    remaining = record(id="102", sysItemId="22")
    with (
        patch.object(mirror, "refresh", AsyncMock(side_effect=[[removed, remaining], [record(), remaining]])) as read,
        patch.object(mirror, "mark_pending", AsyncMock()),
        patch.object(cli, "call", AsyncMock()) as call,
    ):
        assert await mirror.refresh_and_release_deleted(Cache(), "12345", {"11"}) == [record(), remaining]
    call.assert_awaited_once_with(cli.RELEASE, {"ids": "101"})
    assert read.await_count == 2


def test_complete_sync_keeps_old_snapshot_on_partial_failure(test_client):
    async def run():
        async with async_db_session() as db, db.begin():
            await db.execute(delete(MirrorModel))
            await db.execute(delete(MirrorStateModel))
        with patch("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(return_value=[record()])):
            assert (await mirror.sync(Cache(), True))["row_count"] == 1
        with patch("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(side_effect=CustomException(msg="网络失败"))):
            with pytest.raises(CustomException):
                await mirror.sync(Cache(), True)
        assert (await mirror.rows())[0]["id"] == "101"
        assert (await mirror.status())["ready"] is True
        # 完整成功的空快照与同步失败不同，允许明确清空。
        with patch("app.plugin.module_product.mapping.service.remote_rows", AsyncMock(return_value=[])):
            assert (await mirror.sync(Cache(), True))["row_count"] == 0
        assert await mirror.rows() == []

    asyncio.run(run())


def test_unbind_writes_once_and_reads_once_even_on_uncertain_response(test_client):
    async def run():
        async with async_db_session() as db, db.begin():
            await db.execute(delete(MirrorModel))
            db.add(mirror.model(record(sysItemId="11", skuOuterId="TEST001-01")))
        with (
            patch.object(mirror, "ensure_ready", AsyncMock()),
            patch.object(cli, "call", AsyncMock(side_effect=CustomException(msg="网络超时"))) as call,
            patch.object(mirror, "refresh", AsyncMock(return_value=[record()])) as read,
            patch.object(mirror, "update_sources", AsyncMock()),
        ):
            result = await mirror.act(Cache(), "101", unbind=True)
        assert "已解绑" in result["message"]
        call.assert_awaited_once_with(cli.RELEASE, {"ids": "101"})
        read.assert_awaited_once_with("12345")
        with patch.object(mirror, "ensure_ready", AsyncMock()), patch.object(cli, "call", AsyncMock()) as call:
            with pytest.raises(CustomException, match="待确认"):
                await mirror.act(Cache(), "101", unbind=True)
            call.assert_not_awaited()
        async with async_db_session() as db, db.begin():
            await db.execute(delete(MirrorModel))

    asyncio.run(run())


async def test_reusable_capture_only_binds_and_reads_once():
    from types import SimpleNamespace

    from app.plugin.module_product.mapping.capture import auto_map

    source = SimpleNamespace(product_id="12345", sys_item_id=11, sku_links=[{"source_sku_id": "7", "source_spec_name": "红", "sku_outer_id": "TEST001-01"}])
    value = record(skuId="7")
    with (
        patch.object(mirror, "ensure_ready", AsyncMock()),
        patch.object(mirror, "rows", AsyncMock(return_value=[value])),
        patch.object(mirror, "mark_pending", AsyncMock()),
        patch.object(mirror, "refresh", AsyncMock(return_value=[{**value, "sysItemId": "11", "skuOuterId": "TEST001-01"}])) as read,
        patch.object(cli, "call", AsyncMock()) as call,
    ):
        await auto_map(None, Cache(), source, 1)
    call.assert_awaited_once_with(cli.BIND, [{"id": 101, "outerIds": ["TEST001-01"], "action": 0}])
    read.assert_awaited_once()
    assert source.sku_links[0]["mapping_id"] == "101"

def test_relative_platform_images_use_cdn_and_keep_first_main():
    value = mirror.public(record(images="img/ibank/main.jpg;img/ibank/other.jpg", skuImage="//cbu01.alicdn.com/img/ibank/sku.jpg"), 0)
    assert value["main_image"] == "https://cbu01.alicdn.com/img/ibank/main.jpg"
    assert value["spec_image"] == "https://cbu01.alicdn.com/img/ibank/sku.jpg"
    assert mirror.image_url("javascript:alert(1)") == ""

def test_add_mapping_validates_local_sku_and_reads_correct_target(test_client):
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=8765401, outer_id="TEST987", title="测试商品")
            db.add(item)
            await db.flush()
            item_id = item.id
            db.add(ItemSkuModel(item_id=item_id, sku_outer_id="TEST987-01", properties_name="红"))
            await db.execute(delete(MirrorModel))
            db.add(mirror.model(record()))
        try:
            with (
                patch.object(mirror, "ensure_ready", AsyncMock()),
                patch.object(cli, "call", AsyncMock()) as call,
                patch.object(mirror, "refresh", AsyncMock(return_value=[record(), record(id="102", sysItemId="8765401", skuOuterId="TEST987-01")])) as read,
                patch.object(mirror, "update_sources", AsyncMock()),
            ):
                result = await mirror.act(Cache(), "101", "TEST987-01")
            assert "已添加" in result["message"]
            call.assert_awaited_once_with(cli.BIND, [{"id": 101, "outerIds": ["TEST987-01"], "action": 0}])
            read.assert_awaited_once()
        finally:
            async with async_db_session() as db, db.begin():
                await db.execute(delete(MirrorModel))
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item_id))
                await db.execute(delete(ItemModel).where(ItemModel.id == item_id))
    asyncio.run(run())


def test_unit_price_uses_platform_sku_price_not_range_or_agreement():
    row = mirror.clean(record(platformPrice=7.8, platformPriceRange="6.8~13.5", priceImport=9.9))
    value = mirror.public(row, 0)
    assert value["unit_price"] == 7.8
    assert value["agreement_price"] == 9.9
    assert "price_range" not in value
    assert mirror.public(mirror.clean(record(platformPrice=0)), 0)["unit_price"] == 0
    assert mirror.public(mirror.clean(record(platformPriceRange="6.8~13.5")), 0)["unit_price"] is None


async def test_stale_local_snapshot_never_syncs_during_capture():
    with patch.object(mirror, "status", AsyncMock(return_value={"ready": True, "stale": True})), patch.object(mirror, "sync", AsyncMock()) as sync:
        await mirror.ensure_ready(None)
    sync.assert_not_awaited()


async def test_uninitialized_snapshot_requires_manual_sync_without_waiting():
    with patch.object(mirror, "status", AsyncMock(return_value={"ready": False, "stale": True})), patch.object(mirror, "sync", AsyncMock()) as sync:
        with pytest.raises(CustomException, match="手动同步"):
            await mirror.ensure_ready(None)
    sync.assert_not_awaited()


async def test_daily_job_forces_full_sync_and_closes_connection():
    from app.plugin.module_product.mapping.jobs import daily_sync
    redis = AsyncMock()
    with patch("app.plugin.module_product.mapping.jobs.Redis.from_url", return_value=redis), patch.object(mirror, "sync", AsyncMock(return_value={"row_count": 3})) as sync:
        assert await daily_sync() == {"row_count": 3}
    sync.assert_awaited_once_with(redis, force=True)
    redis.aclose.assert_awaited_once()

def test_no_sku_master_is_available_as_mapping_target(test_client):
    from app.plugin.module_product.archive.model import ItemModel
    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=8765402, outer_id="TEST-NOSKU", title="测试无规格商品")
            db.add(item)
            await db.flush()
            item_id = item.id
            await db.execute(delete(MirrorModel))
            db.add(mirror.model(record()))
        try:
            async with async_db_session() as db:
                assert (await mirror.target_skus(db, "TEST-NOSKU"))[0]["code"] == "TEST-NOSKU"
            with (
                patch.object(mirror, "ensure_ready", AsyncMock()),
                patch.object(cli, "call", AsyncMock()) as call,
                patch.object(mirror, "refresh", AsyncMock(return_value=[record(sysItemId="8765402", outerId="TEST-NOSKU")])) as read,
                patch.object(mirror, "update_sources", AsyncMock()),
            ):
                assert "已添加" in (await mirror.act(Cache(), "101", "TEST-NOSKU"))["message"]
            call.assert_awaited_once_with(cli.BIND, [{"id": 101, "outerIds": ["TEST-NOSKU"], "action": 0}])
            read.assert_awaited_once()
        finally:
            async with async_db_session() as db, db.begin():
                await db.execute(delete(MirrorModel))
                await db.execute(delete(ItemModel).where(ItemModel.id == item_id))
    asyncio.run(run())

async def test_expired_lock_cannot_release_a_new_owner():
    cache = Cache()
    async with mirror.write_lock(cache):
        cache.values["product:mapping:mirror-write"] = "new-owner"
    assert cache.values["product:mapping:mirror-write"] == "new-owner"


def test_manual_bind_rejects_existing_relationship_before_cli(test_client):
    verified = []
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=8765403, outer_id="TEST986", title="测试商品")
            db.add(item)
            await db.flush()
            item_id = item.id
            db.add(ItemSkuModel(item_id=item_id, sku_outer_id="TEST986-01", properties_name="红"))
            await db.execute(delete(MirrorModel))
            db.add(mirror.model(record(sysItemId="11", skuOuterId="TEST001-01")))
        try:
            with patch.object(mirror, "ensure_ready", AsyncMock()), patch.object(cli, "call", AsyncMock()) as call, patch.object(mirror, "refresh", AsyncMock(return_value=verified)) as refresh, patch.object(mirror, "update_sources", AsyncMock()) as update:
                with pytest.raises(CustomException, match="确认更换"):
                    await mirror.act(Cache(), "101", "TEST986-01")
                call.assert_not_awaited()
                refresh.assert_not_awaited()
                update.assert_not_awaited()
                async with async_db_session() as db, db.begin():
                    entry = await db.get(MirrorModel, "101")
                    entry.payload = mirror.clean(record(sysItemId="8765403", skuOuterId="TEST986-01"))
                result = await mirror.act(Cache(), "101", "TEST986-01")
                assert "已存在" in result["message"]
                call.assert_not_awaited()
                refresh.assert_not_awaited()
        finally:
            async with async_db_session() as db, db.begin():
                await db.execute(delete(MirrorModel))
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item_id))
                await db.execute(delete(ItemModel).where(ItemModel.id == item_id))
    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["success", "occupied", "stale", "ambiguous"])
def test_confirmed_replace_and_target_conflicts(test_client, scenario):
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=8765410, outer_id="TEST985", title="测试商品")
            db.add(item)
            await db.flush()
            item_id = item.id
            db.add(ItemSkuModel(item_id=item_id, sku_outer_id="TEST985-01", properties_name="红"))
            await db.execute(delete(MirrorModel))
            db.add(mirror.model(record(sysItemId="11", skuOuterId="TEST001-01")))
            if scenario == "occupied":
                db.add(mirror.model(record(id="102", productId="99999", sysItemId="8765410", skuOuterId="TEST985-01")))
        try:
            verified = [record(sysItemId="8765410", skuOuterId="TEST985-01")]
            if scenario == "ambiguous":
                verified.append(record(id="103", sysItemId="11", skuOuterId="TEST001-01"))
            with (
                patch.object(mirror, "ensure_ready", AsyncMock()),
                patch.object(cli, "call", AsyncMock()) as call,
                patch.object(mirror, "refresh", AsyncMock(return_value=verified)),
                patch.object(mirror, "update_sources", AsyncMock()),
            ):
                kwargs = dict(replace_confirmed=True, expected_code="stale" if scenario == "stale" else "TEST001-01")
                if scenario == "success":
                    assert "已更换" in (await mirror.act(Cache(), "101", "TEST985-01", **kwargs))["message"]
                else:
                    message = {"occupied": "已被映射", "stale": "已变化", "ambiguous": "未确认"}[scenario]
                    with pytest.raises(CustomException, match=message):
                        await mirror.act(Cache(), "101", "TEST985-01", **kwargs)
                if scenario in {"success", "ambiguous"}:
                    call.assert_awaited_once_with(cli.BIND, [{"id": 101, "outerIds": ["TEST985-01"], "action": 2}])
                else:
                    call.assert_not_awaited()
        finally:
            async with async_db_session() as db, db.begin():
                await db.execute(delete(MirrorModel))
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item_id))
                await db.execute(delete(ItemModel).where(ItemModel.id == item_id))
    asyncio.run(run())


def test_target_options_filter_occupied_skus_before_limit(test_client):
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
    async def run():
        async with async_db_session() as db, db.begin():
            item = ItemModel(sys_item_id=8765411, outer_id="TEST984", title="测试商品")
            master = ItemModel(sys_item_id=8765412, outer_id="TEST984-MASTER", title="测试无规格商品")
            db.add_all([item, master])
            await db.flush()
            ids = [item.id, master.id]
            await db.execute(delete(MirrorModel))
            for i in range(1, 106):
                code = f"TEST984-{i:03}"
                db.add(ItemSkuModel(item_id=item.id, sku_outer_id=code, properties_name=str(i)))
                if i < 105:
                    db.add(mirror.model(record(id=str(i), sysItemId="8765411", skuOuterId=code)))
            db.add(mirror.model(record(id="200", sysItemId="8765412", outerId="TEST984-MASTER")))
        try:
            async with async_db_session() as db:
                result = await mirror.target_skus(db, "TEST984")
                assert [r["code"] for r in result] == ["TEST984-105"]
        finally:
            async with async_db_session() as db, db.begin():
                await db.execute(delete(MirrorModel))
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id.in_(ids)))
                await db.execute(delete(ItemModel).where(ItemModel.id.in_(ids)))
    asyncio.run(run())
