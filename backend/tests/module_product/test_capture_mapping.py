"""确认后的采集流程：来源判重、远端恢复与保留规格匹配。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.exceptions import CustomException
from app.plugin.module_product.mapping.capture import canonical, match_retained, preflight


@pytest.fixture(autouse=True)
def ready_mirror():
    with patch("app.plugin.module_product.mapping.capture.mirror.ensure_ready", AsyncMock()):
        yield


def test_canonical_discards_query_and_fragment():
    assert canonical("https://detail.1688.com/offer/12345.html?share=x#detail") == (
        "12345", "https://detail.1688.com/offer/12345.html")


def test_match_only_retained_skus_ignores_order_and_edited_name():
    rows = [{"skuId": n, "specId": f"spec-{n}", "specName": f"原始{n}"} for n in range(10)]
    links = [{"source_sku_id": str(n), "source_spec_name": f"原始{n}", "sku_outer_id": f"TEST-{n}"} for n in [7, 2, 9, 0, 3]]
    result = match_retained(links, list(reversed(rows)))
    assert [r.spec_id for r in result] == ["spec-7", "spec-2", "spec-9", "spec-0", "spec-3"]


def test_ambiguous_attributes_never_guess():
    with pytest.raises(CustomException, match="不一致"):
        match_retained([{"source_spec_name": "红", "sku_outer_id": "TEST-01"}], [
            {"specName": "红", "specId": "one"}, {"specName": "红", "specId": "two"}])


def test_attribute_delimiters_preserve_exact_values():
    choices = match_retained([{"source_spec_name": "红>大号", "sku_outer_id": "TEST-01"}],
                             [{"specName": "红;大号", "specId": "red-large"}])
    assert choices[0].spec_id == "red-large"


def test_platform_without_skus_matches_explicit_default_only():
    choices = match_retained([{"source_spec_name": "默认", "sku_outer_id": "TEST-01"}],
                             [{"specName": "", "skuId": 0, "specId": ""}])
    assert choices[0].spec_id == ""


async def test_local_duplicate_stops_before_cli():
    db = AsyncMock()
    db.scalar.return_value = SimpleNamespace(is_deleted=False, status=0, active_status=1)
    db.scalars.return_value = SimpleNamespace(all=lambda: [SimpleNamespace(id=1, sys_item_id=1, outer_id="TEST001")])
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock()) as remote:
        result = await preflight(None, db, None, "12345")
    assert result["state"] == "exists"
    remote.assert_not_awaited()


async def test_deleted_source_target_releases_duplicate_guard():
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [SimpleNamespace(id=1, sys_item_id=1, outer_id="TEST001")])
    db.scalar.return_value = SimpleNamespace(id=2, is_deleted=True, status=1, active_status=0)
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock(return_value=[])) as remote:
        result = await preflight(None, db, None, "12345")
    assert result["state"] == "new"
    assert db.execute.await_count == 4
    remote.assert_awaited_once()


async def test_multiple_remote_targets_are_not_imported():
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [])
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock(return_value=[
        {"sysItemId": 11}, {"sysItemId": 22},
    ])):
        result = await preflight(None, db, None, "12345")
    assert result["state"] == "multiple"
    db.scalar.assert_not_awaited()


async def test_single_mapping_links_existing_local_erp_item():
    db = AsyncMock()
    db.add = lambda value: None
    db.scalars.return_value = SimpleNamespace(all=lambda: [])
    db.scalar.return_value = SimpleNamespace(outer_id="TEST001", is_deleted=False, status=0, active_status=1)
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock(return_value=[
        {"sysItemId": 11, "skuId": 2, "skuOuterId": "TEST001-01", "id": 3, "specId": "spec"},
    ])):
        result = await preflight(None, db, None, "12345")
    assert result["state"] == "linked"
    db.flush.assert_awaited_once()


async def test_unbound_platform_rows_follow_normal_capture_flow():
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [])
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock(return_value=[{"id": 3}])):
        result = await preflight(None, db, None, "12345")
    assert result == {"state": "new"}


async def test_capture_releases_only_verified_deleted_targets():
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [])
    db.scalar.return_value = None
    prefix = "app.plugin.module_product.mapping.capture.mirror."
    with (
        patch(prefix + "rows", AsyncMock(return_value=[{"id": "3", "sysItemId": "11"}])),
        patch(prefix + "confirmed_deleted_items", AsyncMock(return_value={"11"})),
        patch(prefix + "refresh_and_release_deleted", AsyncMock(return_value=[{"id": "3"}])) as release,
    ):
        assert await preflight(None, db, None, "12345") == {"state": "new"}
    release.assert_awaited_once_with(None, "12345", {"11"})


def test_preflight_route_and_source_table(test_client, auth_headers):
    # 实际测试应用建表并调用路由，确保来源模型被发现。
    with patch("app.plugin.module_product.mapping.capture.mirror.rows", AsyncMock(return_value=[])):
        response = test_client.post("/product/mapping/1688/preflight", json={"source": "12345"}, headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["state"] == "new"
    assert test_client.post("/product/mapping/1688/submit", json={}, headers=auth_headers).status_code == 404


def test_source_migration_roundtrip():
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    file = Path(__file__).parents[2] / "app/alembic/versions/2026_12_01_1200_a1688source01.py"
    spec = importlib.util.spec_from_file_location("source_migration", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            assert "epc_1688_source" in inspect(connection).get_table_names()
            module.downgrade()
            assert "epc_1688_source" not in inspect(connection).get_table_names()
    engine.dispose()


@pytest.mark.parametrize("enabled", [False, True])
async def test_publish_persists_source_before_mapping_and_keeps_created_item_on_failure(enabled):
    from app.plugin.module_product.archive.schema import ItemCreateSchema
    from app.plugin.module_product.archive.service import ProductArchiveService
    from tests.module_product.test_1688_mapping import Cache

    db = AsyncMock()
    added = []
    db.add = added.append
    service = ProductArchiveService(SimpleNamespace(user=SimpleNamespace(id=7)), db, Cache())
    service._create = AsyncMock(return_value={"id": 1, "sys_item_id": 12, "outer_id": "TEST001", "sku_outer_ids": ["TEST001-01"]})
    data = ItemCreateSchema(seller_cat_cid=1, title="测试", source_url="https://detail.1688.com/offer/12345.html?a=b", auto_mapping=enabled,
                            skus=[{"properties_name": "编辑后的名称", "source_sku_id": "7", "source_spec_name": "原始名称"}])
    async def fail_mapping(*args):
        assert db.commit.await_count == 1
        raise CustomException(msg="网络超时")
    with (
        patch("app.plugin.module_product.mapping.capture.preflight", AsyncMock(return_value={"state": "new"})),
        patch("app.plugin.module_product.mapping.capture.auto_map", AsyncMock(side_effect=fail_mapping)) as auto,
    ):
        result = await service._create_source(data)
    assert result["outer_id"] == "TEST001"
    assert result["mapping_state"] == ("failed" if enabled else "disabled")
    assert added[0].source_url.endswith("12345.html")
    assert added[0].sku_links[0]["source_spec_name"] == "原始名称"
    assert service._create.await_count == 1
    assert auto.await_count == int(enabled)


async def test_network_reads_retry_but_auth_failures_do_not():
    from app.plugin.infra.integration import kuaimai_cli as cli
    with patch.object(cli, "_call_once", AsyncMock(side_effect=[CustomException(msg="网络失败"), {"records": []}])) as call:
        with patch.object(cli.asyncio, "sleep", AsyncMock()):
            assert await cli.call(cli.PAGE, {}) == {"records": []}
        assert call.await_count == 2
    with patch.object(cli, "_call_once", AsyncMock(side_effect=CustomException(msg="授权失效"))) as call:
        with pytest.raises(CustomException):
            await cli.call(cli.PAGE, {})
        assert call.await_count == 1


def test_publish_phase_commit_works_inside_request_transaction(test_client):
    import asyncio

    from sqlalchemy import delete, select

    from app.core.database import async_db_session
    from app.plugin.module_product.archive.schema import ItemCreateSchema
    from app.plugin.module_product.archive.service import ProductArchiveService
    from app.plugin.module_product.mapping.model import SourceModel
    from tests.module_product.test_1688_mapping import Cache

    async def run():
        data = ItemCreateSchema(seller_cat_cid=1, title="测试", source_url="43210", auto_mapping=True,
                                skus=[{"properties_name": "红", "source_sku_id": "7", "source_spec_name": "红"}])
        with (
            patch("app.plugin.module_product.mapping.capture.preflight", AsyncMock(return_value={"state": "new"})),
            patch("app.plugin.module_product.mapping.capture.auto_map", AsyncMock(side_effect=CustomException(msg="网络超时"))),
            patch.object(ProductArchiveService, "_create", AsyncMock(return_value={"id": 1, "sys_item_id": 42, "outer_id": "TEST042", "sku_outer_ids": ["TEST042-01"]})),
        ):
            async with async_db_session() as db, db.begin():
                result = await ProductArchiveService(SimpleNamespace(user=SimpleNamespace(id=7)), db, Cache()).create(data)
                assert result["mapping_state"] == "failed"
        async with async_db_session() as db, db.begin():
            row = await db.scalar(select(SourceModel).where(SourceModel.product_id == "43210"))
            assert row is not None and row.outer_id == "TEST042" and row.mapping_state == "failed"
            await db.execute(delete(SourceModel).where(SourceModel.product_id == "43210"))
    asyncio.run(run())


async def test_publish_race_multiple_targets_returns_management_notice_without_new_item():
    import json

    from app.plugin.module_product.archive.controller import create_item_controller
    from app.plugin.module_product.archive.schema import ItemCreateSchema
    from app.plugin.module_product.archive.service import ProductArchiveService

    data = ItemCreateSchema(seller_cat_cid=1, title="测试", source_url="12345", skus=[{"properties_name": "红"}])
    result = {"mapping_state": "multiple", "mapping_message": "请到映射管理"}
    with patch.object(ProductArchiveService, "create", AsyncMock(return_value=result)):
        response = await create_item_controller(None, None, None, data)
    assert json.loads(response.body)["data"]["mapping_state"] == "multiple"
