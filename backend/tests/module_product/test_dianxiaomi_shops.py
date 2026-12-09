import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import CustomException
from app.plugin.infra.crawler.product_jobs import dianxiaomi_page
from app.modules.system.user.model import UserModel
from app.plugin.module_ecommerce.store.model import StoreModel
from app.plugin.module_ecommerce.store.service import StoreService
from app.plugin.module_product.archive.model import ItemModel
from app.plugin.module_product.capture import pool_service
from app.plugin.module_product.capture import service as capture_service
from app.plugin.module_product.capture.pool_model import CapturedProduct
from app.plugin.module_product.dianxiaomi import batch_service
from app.plugin.module_product.dianxiaomi.listing import package_fields
from app.plugin.module_product.mapping.model import SourceModel
from tests.conftest import _app


def test_workflow_routes_replace_shop_mapping_routes():
    paths = _app.openapi()["paths"]
    assert not any(path.startswith("/product/dianxiaomi/shops") for path in paths)
    assert paths["/product/dianxiaomi/workflow/options"]["get"]["security"]
    assert paths["/product/dianxiaomi/workflow/session"]["get"]["security"]
    assert paths["/product/dianxiaomi/workflow/login"]["post"]["security"]


async def test_shop_catalog_opens_draft_pages_and_allows_delayed_store_tags(monkeypatch):
    def page_for(platform):
        path = dianxiaomi_page.DRAFTS[platform][1]
        url = dianxiaomi_page.ORIGIN + path
        tags = Mock()
        tags.filter.return_value = tags
        tags.all_inner_texts = AsyncMock(return_value=["全部", f"{platform} 测试店"])

        async def wait_for(*, timeout):
            assert timeout >= 11000

        tags.first.wait_for = AsyncMock(side_effect=wait_for)
        return SimpleNamespace(url=url, locator=Mock(return_value=tags), goto=AsyncMock())

    aliexpress = page_for("aliexpress_full")
    coupang = page_for("coupang")
    context = SimpleNamespace(new_page=AsyncMock(side_effect=[aliexpress, coupang]))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
    launch = AsyncMock(return_value=browser)
    playwright = MagicMock()
    playwright.__aenter__.return_value = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(async_playwright=lambda: playwright))
    result = await dianxiaomi_page.list_claim_shops({}, executable="chrome")

    assert launch.call_args.kwargs["headless"]
    browser.new_context.assert_awaited_once_with(storage_state={}, locale="zh-CN")
    browser.close.assert_awaited_once()
    aliexpress.goto.assert_awaited_once_with(aliexpress.url, wait_until="commit", timeout=8000)
    coupang.goto.assert_awaited_once_with(coupang.url, wait_until="commit", timeout=8000)
    assert result == {
        "shops": [
            {"platform": "aliexpress_full", "name": "aliexpress_full 测试店"},
            {"platform": "coupang", "name": "coupang 测试店"},
        ],
        "unavailable_platforms": [],
    }


@pytest.mark.parametrize("state", ["not_logged_in", "valid"])
async def test_dianxiaomi_session_uses_its_own_collector(monkeypatch, state):
    read_status = AsyncMock(return_value={"state": state})

    async def run(_action, call, *, credentials_file):
        assert credentials_file == "dianxiaomi-test.json"
        return await call(SimpleNamespace(session_status=read_status))

    monkeypatch.setattr(capture_service, "_run", run)
    monkeypatch.setattr(batch_service, "capture_settings", lambda: SimpleNamespace(
        DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE="dianxiaomi-test.json",
    ))
    result = await batch_service.login_status()

    read_status.assert_awaited_once_with("dianxiaomi", "default-dianxiaomi")
    assert result["display"] == state


@pytest.mark.asyncio
async def test_batch_uses_current_store_names_without_mapping_table(monkeypatch):
    auth = SimpleNamespace(user=SimpleNamespace(id=1, is_superuser=True))
    engine = create_async_engine("sqlite+aiosqlite://")
    request = AsyncMock(return_value={"state": "ready", "shops": [
        {"platform": "aliexpress_full", "name": "测试店 a"},
        {"platform": "coupang", "name": "测试店 A"},
    ]})

    async def collector_call(_action, call):
        return await call(SimpleNamespace(request=request))

    monkeypatch.setattr(batch_service, "_collector_call", collector_call)
    try:
        async with engine.begin() as connection:
            for table in (UserModel.__table__, StoreModel.__table__, ItemModel.__table__, SourceModel.__table__):
                await connection.run_sync(table.create)
        async with AsyncSession(engine) as db:
            url = "https://detail.1688.com/offer/1.html"
            db.add_all([
                StoreModel(id=1, kuaimai_shop_id="test-1", store_name="测试店 A", kuaimai_short_title="测试店 A", platform="速卖通全托管", status=0),
                StoreModel(id=2, kuaimai_shop_id="test-2", store_name="测试店 A", platform="Coupang", status=0),
                StoreModel(id=3, kuaimai_shop_id="test-3", store_name="已停用", platform="Coupang", status=1),
                StoreModel(id=4, kuaimai_shop_id="test-4", store_name="其他平台", platform="其他平台", status=0),
                StoreModel(id=5, kuaimai_shop_id="test-5", store_name="未授权店", platform="速卖通全托管", status=0),
                ItemModel(sys_item_id=1, outer_id="TEST01", title="测试商品"),
                SourceModel(id=1, product_id="1", source_url=url, sys_item_id=1, outer_id="TEST01"),
            ])
            await db.flush()
            store = await StoreService(auth, db).ensure_store(kuaimai_shop_id="test-1", store_name="原全称", platform="速卖通全托管")
            assert store.store_name == "测试店 A"
            assert [shop["id"] for shop in await batch_service.eligible_shops(auth, db)] == [1, 2, 5]
            matched, state, _ = await batch_service.matched_shops(await batch_service.eligible_shops(auth, db))
            assert state == "ready"
            assert [(shop["id"], shop["target_name"]) for shop in matched] == [(1, "测试店 a"), (2, "测试店 A")]
            await batch_service.submit_batch(auth, db, [1], [1, 2], "test-batch")
            request.assert_awaited_with(
                "POST", "dianxiaomi/jobs", headers={"Idempotency-Key": "dx:1:test-batch"},
                json={"source_urls": [url], "shops": [
                    {"platform": "aliexpress_full", "name": "测试店 a", "draft_name": "测试店 a"},
                    {"platform": "coupang", "name": "测试店 A", "draft_name": "测试店 A"},
                ]},
            )
            with pytest.raises(CustomException, match="唯一匹配"):
                await batch_service.submit_batch(auth, db, [1], [5], "test-unmatched")
            with pytest.raises(CustomException, match="停用"):
                await batch_service.submit_batch(auth, db, [1], [3], "test-disabled")
            assert sum(call.args[0] == "POST" for call in request.await_args_list) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_skus", [False, True])
async def test_capture_pool_assigns_stable_codes_without_creating_an_erp_item(monkeypatch, filter_skus):
    engine = create_async_engine("sqlite+aiosqlite://")
    url = "https://detail.1688.com/offer/1.html"
    monkeypatch.setattr(pool_service, "formal_product", AsyncMock(return_value=None))
    monkeypatch.setattr(pool_service, "categories", AsyncMock(return_value=[{"code": "fixture", "name": "测试类目"}]))
    monkeypatch.setattr(pool_service, "current_product", AsyncMock(return_value={"result": {
        "source_id": "1", "title": "测试商品",
        "sku": {"variants": [{"source_sku_id": "100", "spec_key": "黑"}, {"spec_key": "白"}]},
    }}))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(CapturedProduct.__table__.create)
        async with AsyncSession(engine) as db:
            retained = [{"source_sku_id": "100", "source_spec_name": "黑"}] if filter_skus else None
            saved = await pool_service.save_product(None, db, url=url, category_code="fixture", retained_skus=retained)
            assert saved["code"] == "collect-FIXTURE-0001"
            repeated = await pool_service.save_product(None, db, url=url + "?tracking=yes", category_code="fixture")
            assert repeated == saved
            product = await db.get(CapturedProduct, saved["id"])
            variants = product.snapshot["sku"]["variants"]
            assert [row["spec_key"] for row in variants] == (["黑"] if filter_skus else ["黑", "白"])
            assert [row["sku_code"] for row in variants] == [
                f"collect-FIXTURE-0001-{ordinal:02d}" for ordinal in range(1, len(variants) + 1)
            ]
            reused = await pool_service.save_product(None, db, url=url, retained_skus=[
                {"source_sku_id": "", "source_spec_name": "白"},
            ])
            assert reused == {**saved, "reused": True}
            assert product.snapshot["sku"]["variants"] == variants
    finally:
        await engine.dispose()


async def test_capture_pool_reuses_existing_formal_code_without_fetching_collector(monkeypatch):
    url = "https://detail.1688.com/offer/1.html"
    lookup = AsyncMock(return_value=(
        SimpleNamespace(id=10), SimpleNamespace(outer_id="FORMAL001", title="测试商品")
    ))
    collect = AsyncMock()
    monkeypatch.setattr(pool_service, "formal_product", lookup)
    monkeypatch.setattr(pool_service, "current_product", collect)
    result = await pool_service.save_product(None, None, url=url)
    assert result == {"id": 10, "code": "FORMAL001", "title": "测试商品", "source_url": url, "from_pool": False}
    collect.assert_not_awaited()


def test_pool_filters_by_unique_original_spec_name_when_sku_id_is_missing():
    selected = [{"source_sku_id": "", "source_spec_name": "白"}]
    assert pool_service._retain_variants([{"spec_key": "黑"}, {"spec_key": "白"}], selected) == [
        {"spec_key": "白"}
    ]
    with pytest.raises(pool_service.CustomException, match="无法唯一匹配"):
        pool_service._retain_variants([{"spec_key": "白"}, {"spec_key": "白"}], selected)


def test_package_autofill_requires_source_evidence_and_explicit_units():
    assert not package_fields({"weight_raw": "2", "weight_unit": "kg"})
    assert package_fields({
        "weight_raw": "700", "weight_unit": "g", "pack_weight": True,
        "package_size": {"length": {"value": "42", "unit": "mm"}, "width": {"value": "8"}},
    }) == {"weight_kg": "0.7", "length_cm": "4.2"}
