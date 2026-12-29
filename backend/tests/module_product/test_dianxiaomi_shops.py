import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import CustomException
from app.plugin.infra.crawler.product_jobs import dianxiaomi_page
from app.modules.system.user.model import UserModel
from app.plugin.module_ecommerce.store.model import StoreModel, StoreTagModel, TagModel
from app.plugin.module_ecommerce.store.schema import StoreUpdateSchema
from app.plugin.module_ecommerce.store.service import StoreService
from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel, ItemSkuModel, SkuDeliveryModel
from app.plugin.module_product.archive.service import ProductArchiveService
from app.plugin.module_product.capture import pool_service
from app.plugin.module_product.capture import service as capture_service
from app.plugin.module_product.capture.pool_model import CapturedProduct, CapturedSku, CodeOwner, ProductCategoryReview
from app.plugin.module_product.dianxiaomi import batch_service
from app.plugin.module_product.dianxiaomi.listing import package_fields
from app.plugin.module_product.mapping.model import MirrorModel, SourceModel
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
async def test_batch_uses_only_tagged_local_stores_without_catalog_request(monkeypatch):
    auth = SimpleNamespace(user=SimpleNamespace(id=1, is_superuser=True))
    engine = create_async_engine("sqlite+aiosqlite://")
    request = AsyncMock(return_value={"matches": [], "state": "queued"})

    async def collector_call(_action, call):
        return await call(SimpleNamespace(request=request))

    monkeypatch.setattr(batch_service, "_collector_call", collector_call)
    url = "https://detail.1688.com/offer/1.html"
    prepared = {url: {"listing": {}, "issues": [{"field": "包装重量"}]}}
    prepare_batch = AsyncMock(return_value=prepared)
    monkeypatch.setattr(batch_service.listing, "prepare_batch", prepare_batch)
    collector_titles = AsyncMock(side_effect=AssertionError("商品列表只读取本地标题"))
    monkeypatch.setattr(batch_service, "_run", collector_titles)
    try:
        async with engine.begin() as connection:
            for table in (
                UserModel.__table__, StoreModel.__table__, TagModel.__table__, StoreTagModel.__table__,
                ItemModel.__table__, ItemSellerCatModel.__table__, ItemSkuModel.__table__, SkuDeliveryModel.__table__,
                SourceModel.__table__, MirrorModel.__table__, CapturedProduct.__table__, ProductCategoryReview.__table__,
            ):
                await connection.run_sync(table.create)
        async with AsyncSession(engine) as db:
            db.add_all([
                StoreModel(id=1, kuaimai_shop_id="test-1", store_name="测试店 A", kuaimai_short_title="测试店 A", platform="速卖通全托管", status=0),
                StoreModel(id=2, kuaimai_shop_id="test-2", store_name="测试店 A", platform="Coupang", status=0,
                           dianxiaomi_enabled=True),
                StoreModel(id=3, kuaimai_shop_id="test-3", store_name="已停用", platform="Coupang", status=1,
                           dianxiaomi_enabled=True),
                StoreModel(id=4, kuaimai_shop_id="test-4", store_name="其他平台", platform="其他平台", status=0,
                           dianxiaomi_enabled=True),
                StoreModel(id=5, kuaimai_shop_id="test-5", store_name="测试店 a", platform="速卖通全托管", status=0),
                ItemModel(sys_item_id=1, outer_id="TEST01", title="测试商品"),
                ItemSkuModel(item_id=1, sku_outer_id="TEST01-01", properties_name="测试规格"),
                SourceModel(id=1, product_id="1", source_url=url, sys_item_id=1, outer_id="TEST01", title="1688 原标题"),
                MirrorModel(id="mirror-1", product_id="1", payload={
                    "title": "测试商品", "images": "//cbu01.alicdn.com/img/ibank/test.jpg",
                }),
            ])
            await db.flush()
            service = StoreService(auth, db)
            assert await batch_service.eligible_shops(auth, db) == []
            assert (await service.update(1, StoreUpdateSchema(dianxiaomi_enabled=True))).dianxiaomi_enabled
            store = await service.ensure_store(kuaimai_shop_id="test-1", store_name="原全称", platform="速卖通全托管")
            assert store.store_name == "测试店 A"
            assert [shop["id"] for shop in await batch_service.eligible_shops(auth, db)] == [1]
            ordinary_user = SimpleNamespace(user=SimpleNamespace(id=2, is_superuser=False))
            assert [(shop["id"], shop["disabled"]) for shop in await batch_service.shop_options(ordinary_user, db)] == [
                (1, False), (2, True),
            ]
            archive = await ProductArchiveService(ordinary_user, db, None).page(1, 10)
            assert [item.outer_id for item in archive.items] == ["TEST01"]
            assert [sku.sku_outer_id for sku in archive.items[0].skus] == ["TEST01-01"]
            assert (await batch_service.source_options(ordinary_user, db, "原标题"))["sources"] == [
                {"id": 1, "title": "1688 原标题", "image": "https://cbu01.alicdn.com/img/ibank/test.jpg",
                 "code": "TEST01", "source_url": url},
            ]
            source = await db.get(SourceModel, 1)
            source.title = None
            await db.flush()
            assert (await batch_service.source_options(auth, db, "1"))["sources"][0]["title"] == ""
            collector_titles.assert_not_awaited()
            request.assert_not_awaited()
            with pytest.raises(CustomException, match="Coupang 暂停新任务入队"):
                await batch_service.submit_batch(auth, db, [1], [1, 2], "test-coupang")
            prepare_batch.assert_not_awaited()
            await batch_service.submit_batch(ordinary_user, db, [1], [1], "test-batch", sku_selections=[
                SimpleNamespace(id=1, from_pool=False, sku_codes=["TEST01-01"], power_supply="电池供电"),
            ])
            assert prepared[url]["listing"]["power_supply"] == "电池供电"
            prepare_batch.assert_awaited_once_with(ordinary_user, db, {url: (1, False)}, {(1, False): ["TEST01-01"]}, redis=None)
            request.assert_awaited_with(
                "POST", "dianxiaomi/jobs", headers={"Idempotency-Key": "dx:2:test-batch"},
                json={"source_urls": [url], "listings": prepared, "shops": [
                    {"platform": "aliexpress_full", "name": "测试店 A", "draft_name": "测试店 A"},
                ]},
            )
            import asyncio
            release = asyncio.Event()

            async def slow_render(*args, **kwargs):
                await release.wait()
                return prepared

            monkeypatch.setattr(batch_service.listing, "snapshot_batch", AsyncMock(return_value=({}, {})))
            monkeypatch.setattr(batch_service.listing, "render_batch", slow_render)
            request.return_value["job_id"] = "a" * 32
            result = await asyncio.wait_for(batch_service.submit_batch(
                ordinary_user, db, [1], [1], "test-async", background=True
            ), 2)
            assert result["job_id"] == "a" * 32
            assert request.await_args.kwargs["json"]["preparation"] == "reserve"
            release.set()
            await asyncio.gather(*batch_service._tasks)
            delivery = request.await_args.kwargs["json"]
            assert delivery["preparation"] == "ready" and delivery["job_id"] == result["job_id"]
            assert delivery["batch"]["listings"] == prepared
            flagged = CapturedProduct(
                source_id="2", source_url="https://detail.1688.com/offer/2.html", code="TEST0001",
                category_code="TEST", sequence=1, title="库内商品",
                snapshot={"title": "库内原始标题", "collected_at": 80},
            )
            db.add(flagged)
            await db.flush()
            review = ProductCategoryReview(product_id=flagged.id, state="abnormal", reason="类目不符")
            db.add(review)
            result = await batch_service.submit_batch(auth, db, [1], [1], "test-mixed", pool_ids=[flagged.id])
            assert result["submitted"] == 1 and "类目待核对" in result["skipped"][0]
            assert request.await_args.kwargs["json"]["source_urls"] == [url]
            blocked = await batch_service.submit_batch(auth, db, [], [1], "test-blocked", pool_ids=[flagged.id])
            assert blocked["submitted"] == 0 and "类目待核对" in blocked["skipped"][0]
            await db.delete(review)
            with pytest.raises(CustomException, match="请选择已启用店小秘采集"):
                await batch_service.submit_batch(auth, db, [1], [5], "test-unmarked")
            with pytest.raises(CustomException, match="可用速卖通全托管店铺"):
                await batch_service.submit_batch(auth, db, [1], [3], "test-disabled")
            assert (await service.update(5, StoreUpdateSchema(dianxiaomi_enabled=True))).dianxiaomi_enabled
            with pytest.raises(CustomException, match="重名"):
                await batch_service.submit_batch(auth, db, [1], [1], "test-ambiguous")
            assert not (await service.update(1, StoreUpdateSchema(dianxiaomi_enabled=False))).dianxiaomi_enabled
            assert [shop["id"] for shop in await batch_service.eligible_shops(auth, db)] == [5]
            assert request.await_count == 7  # 两次同步提交各两次，后台路径预检、登记、交付各一次
            assert request.await_args_list[0].args == ("POST", "dianxiaomi/preflight")
            request.return_value = {"matches": [dict(url=url, platform="aliexpress_full", name=(await batch_service.eligible_shops(auth, db))[0]["name"],
                                                     busy=False, record="draft")]}
            prepare_batch.reset_mock()
            result = await batch_service.submit_batch(ordinary_user, db, [1], [5], "repeat")
            assert not result["submitted"] and result["skipped"]
            prepare_batch.assert_not_awaited()
            request.return_value = {"items": [{"source_url": url, "state": "existing"}]}
            assert (await batch_service.batch_result(db, "fixture"))["items"][0]["image"] == (
                "https://cbu01.alicdn.com/img/ibank/test.jpg"
            )
            pool_options = await batch_service.source_options(ordinary_user, db, "2")
            assert [(row["code"], row["from_pool"]) for row in pool_options["sources"]] == [("TEST0001", True)]
            newest = await batch_service.source_options(auth, db, times={url: 99}, page_size=1)
            assert newest["total"] == 2 and newest["sources"][0]["code"] == "TEST01"
            second = await batch_service.source_options(auth, db, times={url: 99}, page_size=1, page=2)
            assert second["sources"] == pool_options["sources"]
            assert (await batch_service.source_options(auth, db, page_size=1))["sources"] == second["sources"]
            shops = [dict(id=i, platform=platform, name=str(i), disabled=False)
                     for i, platform in enumerate(("aliexpress_full", "coupang", "aliexpress_full"), 1)]
            monkeypatch.setattr(batch_service, "shop_options", AsyncMock(return_value=shops))
            monkeypatch.setattr(batch_service, "_run", AsyncMock(return_value={url: 99}))
            request.return_value = [url]
            result = await batch_service.pool_options(auth, db, "", [1, 2], 2, 1)
            assert result["total"] == result["page"] == 1 and result["sources"] == second["sources"]
            assert [s["name"] for s in request.await_args.kwargs["json"]["shops"]] == ["1", "2"]
            with pytest.raises(CustomException, match="每个平台"):
                await batch_service.pool_options(auth, db, "", [1, 3], 1, 20)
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
            from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
            for model in (CapturedProduct, CapturedSku, CodeOwner, ItemModel, ItemSkuModel):
                await connection.run_sync(model.__table__.create)
        async with AsyncSession(engine) as db:
            retained = [{"source_sku_id": "100", "source_spec_name": "黑"}] if filter_skus else None
            snapshot = pool_service.current_product.return_value["result"]
            snapshot["price_tiers"] = [{"price": "0"}, {"price": None}]
            snapshot["sku"]["variants"][0]["price"] = "0"
            with pytest.raises(CustomException, match="1688 采集缺价：黑"):
                await pool_service.save_product(None, db, url=url, category_code="fixture", retained_skus=retained)
            snapshot["sku"]["variants"][0]["price"] = "2"
            if not filter_skus:
                snapshot["price_tiers"] = [{"price": "3"}]
            from app.plugin.module_product.capture.controller import PoolSaveInput
            data = PoolSaveInput(url=url, category_code="fixture")
            if filter_skus:
                data = PoolSaveInput(url=url, category_code="fixture", title="确认商品", retained_skus=[
                    {**retained[0], "name": " 黑色 ", "weight": 0.25},
                ])
            saved = await pool_service.save_product(None, db, **data.model_dump(exclude_unset=True))
            assert saved["code"] == "SXY-FIXTURE0001"
            repeated = await pool_service.save_product(None, db, url=url + "?tracking=yes", category_code="fixture")
            assert repeated == saved
            product = await db.get(CapturedProduct, saved["id"])
            variants = product.snapshot["sku"]["variants"]
            if filter_skus:
                from sqlalchemy import select
                sku = (await db.scalars(select(CapturedSku))).one()
                assert product.title == "确认商品" and product.snapshot["title"] == "测试商品"
                assert sku.sku_name == variants[0]["library_name"] == "黑色"
                assert sku.weight_kg == variants[0]["library_weight"] == 0.25
                assert sku.source_sku_id == "100" and sku.source_spec_name == "黑"
                assert "library_name" not in snapshot["sku"]["variants"][0]
            assert [row["spec_key"] for row in variants] == (["黑"] if filter_skus else ["黑", "白"])
            assert [row["sku_code"] for row in variants] == [
                f"SXY-FIXTURE0001-{ordinal:02d}" for ordinal in range(1, len(variants) + 1)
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

@pytest.mark.asyncio
async def test_batch_restore_keeps_source_sku_code_and_never_reassigns_removed_code(monkeypatch):
    from sqlalchemy import select
    from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel

    engine = create_async_engine("sqlite+aiosqlite://")
    monkeypatch.setattr(pool_service, "formal_product", AsyncMock(return_value=None))
    monkeypatch.setattr(pool_service, "categories", AsyncMock(return_value=[{"code": "fixture", "path": []}]))
    url = "https://detail.1688.com/offer/1.html"

    def snapshot(*identifiers):
        return {"source_id": "1", "title": "Fixture", "sku": {"variants": [
            {"source_sku_id": key, "spec_key": key, "price": 2} for key in identifiers
        ]}}

    try:
        async with engine.begin() as connection:
            for model in (CapturedProduct, CapturedSku, CodeOwner, ItemModel, ItemSkuModel):
                await connection.run_sync(model.__table__.create)
        async with AsyncSession(engine) as db:
            result = await pool_service.save_product(None,db,url=url,category_code="fixture",prepared_snapshot=snapshot("A","B"))
            product = await db.get(CapturedProduct,result["id"])
            product.is_deleted = True
            await db.flush()
            restored = await pool_service.save_product(None,db,url=url,category_code="fixture",prepared_snapshot=snapshot("B","C"))
            assert restored["code"] == result["code"]
            assert [(row["source_sku_id"],row["sku_code"][-2:]) for row in product.snapshot["sku"]["variants"]] == [("B","02"),("C","03")]
            variants = list(await db.scalars(select(CapturedSku).order_by(CapturedSku.id)))
            assert [(row.source_sku_id,row.is_active) for row in variants] == [("A",False),("B",True),("C",True)]
            await db.rollback()
    finally:
        await engine.dispose()
