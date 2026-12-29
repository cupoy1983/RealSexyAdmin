from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import CustomException
from app.plugin.module_product.archive import service as archive_service
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SellerCatModel
from app.plugin.module_product.capture import pool_service
from app.plugin.module_product.capture.pool_model import CapturedProduct, CapturedSku, CodeOwner, ProductCategoryReview
from app.plugin.module_product.library import category_review, service
from app.plugin.module_product.mapping import capture as source_capture
from app.plugin.module_product.mapping.model import SourceModel
from tests.conftest import _app


def test_library_routes_discovered():
    paths = _app.openapi()["paths"]
    assert paths["/product/library/products"]["get"]["security"]
    assert paths["/product/library/products/{identifier}"]["delete"]["security"]
    assert paths["/product/library/products/{identifier}/transfer"]["post"]["security"]


@pytest.mark.asyncio
async def test_library_edit_transfer_and_delete_preserve_source_and_codes(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    source_url = "https://detail.1688.com/offer/12345.html"
    snapshot = {
        "source_id": "12345", "title": "测试商品", "price_tiers": [{"price": "2"}], "images": ["https://example.com/main.jpg"],
        "sku": {
            "properties": [{"values": [{"name": "白", "imageUrl": "//example.com/white.jpg"}]}],
            "variants": [
                {"source_sku_id": "10", "spec_key": "白", "price": "1.2", "weight_raw": "100", "weight_unit": "g"},
                {"source_sku_id": "20", "spec_key": "灰"},
                {"source_sku_id": "30", "spec_key": "黑"},
            ],
        },
    }
    options = [{"code": "demo", "name": "测试类目", "path": [{"id": 1, "name": "上级"}, {"id": 2, "name": "测试类目"}]}]
    monkeypatch.setattr(service, "categories", AsyncMock(return_value=options))
    monkeypatch.setattr(pool_service, "categories", AsyncMock(return_value=options))
    monkeypatch.setattr(pool_service, "formal_product", AsyncMock(return_value=None))
    read_current = AsyncMock(return_value={"result": snapshot})
    monkeypatch.setattr(pool_service, "current_product", read_current)
    def published_item(*_, outer_id, title, **__):
        return SimpleNamespace(id=12, sys_item_id=12, outer_id=outer_id, title=title)

    publish = AsyncMock(side_effect=published_item)
    monkeypatch.setattr(archive_service, "publish_new_item", publish)
    monkeypatch.setattr(source_capture, "preflight", AsyncMock(return_value={"state": "new"}))
    try:
        async with engine.begin() as connection:
            for model in (CapturedProduct, CapturedSku, CodeOwner, ProductCategoryReview, SourceModel, ItemModel, ItemSkuModel, SellerCatModel):
                await connection.run_sync(model.__table__.create)
        async with AsyncSession(engine) as db:
            db.add_all([
                ItemModel(sys_item_id=11, outer_id="DEMO011", title="存量商品"),
                SellerCatModel(cid=42, parent_cid=0, name="快麦类目", code_prefix="DEMO"),
            ])
            saved = await pool_service.save_product(None, db, url=source_url, category_code="demo")
            assert saved["code"] == "SXY-DEMO0001"
            identifier = saved["id"]
            listing = await service.list_products(db, keyword="DEMO", category_id=1, page=1, page_size=20)
            assert listing["total"] == 1
            assert listing["items"][0]["variant_count"] == 3
            detail = await service.detail(db, identifier)
            first, second, third = detail["variants"]
            assert first["image"] == "https://example.com/white.jpg"
            assert first["weight"] == 0.1
            first["name"] = "白色"
            first["cost"] = 2
            await service.edit_product(db, identifier, service.ProductEdit(title="修改后标题", variants=[first, second, third]))
            row = await service.get_product(db, identifier)
            selection = service.ProductTransfer(seller_cat_cid=42, sku_codes=[third["code"], first["code"]])
            data = service.transfer_data(row, selection)
            assert data.source_url == source_url
            assert data.title == "修改后标题"
            assert data.source_title == snapshot["title"]
            assert data.auto_mapping is False
            assert data.skus[0].source_sku_id == "10"
            assert data.skus[0].source_spec_name == "白"
            assert data.skus[0].properties_name == "白色"
            assert data.skus[0].purchase_price == 1.2
            assert data.skus[1].source_sku_id == "30"
            assert data.skus[1].sku_pic_path is None
            redis = SimpleNamespace(set=AsyncMock(return_value=True), delete=AsyncMock())
            result = await archive_service.ProductArchiveService(None, db, redis)._create_source(data)
            assert result["outer_id"] == saved["code"]
            assert result["sku_outer_ids"] == [first["code"], third["code"]]
            origin = await db.get(SourceModel, result["source_id"])
            assert origin.title == snapshot["title"]
            assert [sku["properties_name"] for sku in publish.call_args.kwargs["skus"]] == ["白色", "黑"]
            await db.refresh(row)
            with pytest.raises(CustomException, match="重复或已失效"):
                service.transfer_data(row, service.ProductTransfer(seller_cat_cid=42, sku_codes=[first["code"]] * 2))
            await service.delete_product(db, identifier)
            assert (await service.list_products(db, keyword="", category_id=None, page=1, page_size=20))["total"] == 0
            with pytest.raises(CustomException, match="已删除"):
                await service.detail(db, identifier)
            restored = await pool_service.save_product(None, db, url=source_url)
            assert restored["code"] == saved["code"]
            assert (await service.detail(db, identifier))["variants"][0]["code"] == first["code"]
            read_current.assert_awaited_once()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_change_category_renumbers_only_library_codes(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    monkeypatch.setattr(service, "categories", AsyncMock(return_value=[{"code": "new"}]))
    try:
        async with engine.begin() as conn:
            for model in (CapturedProduct, CapturedSku, CodeOwner, ProductCategoryReview, SourceModel, ItemModel, ItemSkuModel):
                await conn.run_sync(model.__table__.create)
        async with AsyncSession(engine) as db:
            row = CapturedProduct(
                source_id="1", source_url="https://detail.1688.com/offer/1.html", title="样品",
                category_code="old", sequence=1, code="collect-old-0001",
                snapshot={"sku": {"variants": [
                    {"sku_code": "collect-old-0001-03", "source_sku_id": "8", "spec_key": "白",
                     "image": "https://example.com/sku.jpg"},
                ]}},
            )
            db.add_all([row, CapturedProduct(
                source_id="2", source_url="https://detail.1688.com/offer/2.html", title="旧样品",
                category_code="new", sequence=9, code="COLLECT-NEW0009", snapshot={}, is_deleted=True,
            )])
            await db.flush()
            from app.plugin.module_product.library.identity import register_product
            await register_product(db, row)
            detail = await service.detail(db, row.id)
            assert detail["category_code"] == "old"
            assert await category_review.mark_platform_mismatch(db, row.id, 0)
            assert not await category_review.mark_platform_mismatch(db, row.id, 0)
            exceptions = await service.list_products(db, keyword="", category_id=None, page=1, page_size=20, abnormal_only=True)
            assert exceptions["total"] == 1 and exceptions["items"][0]["category_abnormal"]
            edit = service.ProductEdit(**detail)
            edit.category_code = "unknown"
            with pytest.raises(CustomException, match="末级"):
                await service.edit_product(db, row.id, edit)
            edit.category_code = "new"
            result = await service.edit_product(db, row.id, edit)
            assert result["code"] == "SXY-NEW0010"
            review = await category_review.review_row(db, row.id)
            assert review.review_complete and review.state == "reviewed"
            assert review.resolution == "运营已变更类目"
            assert not await category_review.mark_platform_mismatch(db, row.id, 0, historical=True)
            assert not await category_review.mark_platform_mismatch(db, row.id, 1, historical=True)
            assert row.source_id == "1" and row.sequence == 10
            assert row.snapshot["sku"]["variants"][0]["source_sku_id"] == "8"
            after = await service.detail(db, row.id)
            assert after["category_code"] == "new"
            assert after["variants"] == [{**detail["variants"][0], "code": "SXY-NEW0010-03"}]
            assert row.snapshot["sku"]["variants"][0]["image"] == "https://example.com/sku.jpg"
            with pytest.raises(CustomException, match="规格已变化"):
                await service.edit_product(db, row.id, edit)
            await service.edit_product(db, row.id, service.ProductEdit(**after))
            assert row.code == "SXY-NEW0010"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_category_ai_review_does_not_recode_and_manual_confirmation_completes(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(category_review, "async_db_session", factory)
    monkeypatch.setattr(category_review, "categories", AsyncMock(return_value=[
        {"code": "old", "path": [{"name": "当前"}]},
        {"code": "new", "path": [{"name": "新类目"}]},
    ]))
    classify = AsyncMock(return_value="new")
    monkeypatch.setattr(category_review, "classify", classify)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(CapturedProduct.__table__.create)
            await conn.run_sync(ProductCategoryReview.__table__.create)
        async with factory.begin() as db:
            row = CapturedProduct(
                source_id="11", source_url="https://detail.1688.com/offer/11.html", code="OLD01",
                category_code="old", sequence=1, title="测试", snapshot={"title": "测试"},
            )
            db.add(row)
            await db.flush()
            identifier = row.id
        assert (await category_review._review_product(identifier))["status"] == "abnormal"
        async with factory.begin() as db:
            product = await db.get(CapturedProduct, identifier)
            assert (product.category_code, product.code) == ("old", "OLD01")
            review = await category_review.review_row(db, identifier)
            assert not review.review_complete and "新类目" in review.reason
            await category_review.confirm_current(db, identifier)
        assert (await category_review._review_product(identifier))["status"] == "skipped"
        classify.assert_awaited_once()
    finally:
        await engine.dispose()
