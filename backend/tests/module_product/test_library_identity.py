import json
import runpy
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import CustomException
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel
from app.plugin.module_product.capture.pool_model import CapturedProduct, CapturedSku, CodeOwner
from app.plugin.module_product.dianxiaomi.model import CategoryCatalog, CategoryMapping
from app.plugin.module_product.library import code_sync, service
from app.plugin.module_product.library import query_service as q
from app.plugin.module_product.library.identity import register_product
from app.plugin.module_product.mapping.model import MirrorModel, SourceModel


def snapshot(code):
    return {
        "sku": {
            "variants": [
                {"sku_code": code + "-01", "spec_key": "白", "source_sku_id": "11", "price": "1.25", "library_cost": 9, "weight_raw": "250", "weight_unit": "g"},
                {"sku_code": code + "-02", "spec_key": "黑", "source_sku_id": "12"},
            ]
        }
    }


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            for model in (CapturedProduct, CapturedSku, CodeOwner, ItemModel, ItemSkuModel, SourceModel, MirrorModel,
                          CategoryCatalog, CategoryMapping):
                await conn.run_sync(model.__table__.create)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            for index, code in enumerate(["A", "B"], 1):
                p = CapturedProduct(source_id=str(index), source_url="test", title="样品", category_code="X", sequence=index, code=code, snapshot=snapshot(code))
                session.add(p)
                await session.flush()
                await register_product(session, p)
            yield session
    finally:
        await engine.dispose()


async def change(db, pid, code):
    data = service.ProductEdit(**await service.detail(db, pid), new_code=code)
    return await service.edit_product(db, pid, data)


@pytest.mark.asyncio
async def test_history_and_protection(db):
    await change(db, 1, "C")
    await change(db, 1, "D")
    rows = await q.get_by_sku_codes(db, ["A-01", "C-01", "D-01", "missing"], lock=True)
    assert rows["missing"] is None
    assert rows["A-01"]["matched_sku_id"] == rows["D-01"]["matched_sku_id"]
    assert rows["C-01"]["historical_match"] and not rows["D-01"]["historical_match"]
    assert rows["D-01"]["skus"][0]["original_price"] == Decimal("1.25")
    assert rows["D-01"]["skus"][0]["weight_kg"] == Decimal("0.25")
    assert (await q.get_by_product_code(db, "A"))["product_code"] == "D"
    assert await q.get_by_product_code(db, "A-01") is None
    await service.delete_product(db, 1)
    assert not (await q.get_by_sku_code(db, "A-01"))["auto_purchase_allowed"]
    for reserved in ["A", "C-01", "D"]:
        with pytest.raises(CustomException):
            await change(db, 2, reserved)


@pytest.mark.asyncio
async def test_spec_fill_atomic(db):
    skus = (await q.get_by_product_code(db, "A"))["skus"]

    def fill(i, spec):
        return dict(product_sku_id=skus[i]["product_sku_id"], source_id="1", source_sku_id=skus[i]["source_sku_id"], source_spec_id=spec)

    with pytest.raises(CustomException):
        await q.batch_fill_source_spec_ids(db, [fill(0, "same"), fill(1, "same")])
    assert not (await q.get_by_product_code(db, "A"))["skus"][0]["source_spec_id"]
    for _ in range(2):
        assert await q.fill_source_spec_id(db, **fill(0, "s1")) == "s1"
    with pytest.raises(CustomException):
        await q.fill_source_spec_id(db, **fill(0, "wrong"))
    assert (await q.get_by_product_code(db, "A"))["skus"][0]["source_spec_id"] == "s1"


@pytest.mark.asyncio
async def test_pending_failure_and_verified_retry(db, monkeypatch):
    item = ItemModel(sys_item_id=100, outer_id="A", title="测试", pub_state="idle")
    db.add(item)
    await db.flush()
    db.add(ItemSkuModel(item_id=item.id, sys_sku_id=111, sku_outer_id="A-01", properties_name="白"))
    source = SourceModel(product_id="1", sys_item_id=100, outer_id="A", source_url="test", sku_links=[{"source_sku_id": "11", "sku_outer_id": "A-01"}])
    mirror = MirrorModel(id="x", product_id="1", sys_item_id="100", payload={"sysSkuId": "111"})
    db.add_all([source, mirror])
    await db.flush()
    assert (await change(db, 1, "C"))["code_sync_status"] == "pending"
    assert not (await q.get_by_product_code(db, "C"))["auto_purchase_allowed"]
    with pytest.raises(CustomException, match="暂停自动采购"):
        await q.require_purchase_sku(db, "A-01")
    client = AsyncMock()
    monkeypatch.setattr(code_sync, "KuaimaiClient", lambda redis: client)

    def remote(code):
        return {"sysItemId": 100, "outerId": code, "title": "测试", "skus": [{"sysSkuId": 111, "skuOuterId": code + "-01", "propertiesName": "白", "purchasePrice": 5}]}

    client.get_item.side_effect = [remote("A"), None, remote("A"), remote("A"), None, remote("C")]
    assert (await code_sync.sync_codes(db, 1, None))["code_sync_status"] == "failed"
    assert not (await q.get_by_sku_code(db, "A-01"))["auto_purchase_allowed"]
    assert (await code_sync.sync_codes(db, 1, None))["code_sync_status"] == "synced"
    assert (await q.get_by_sku_code(db, "A-01"))["auto_purchase_allowed"]
    assert (await q.require_purchase_sku(db, "A-01"))["product_code"] == "C"
    assert source.outer_id == "C" and source.sku_links[0]["sku_outer_id"] == "C-01"
    assert mirror.payload["skuOuterId"] == "C-01"
    assert client.add_or_update_item.call_args.args[0]["skus"][0]["purchasePrice"] == 5


@pytest.mark.parametrize("storage", ["json", "text"])
def test_migrate_and_downgrade(storage):
    migration = runpy.run_path(str(Path(__file__).parents[2] / "app/alembic/versions/2026_12_15_product_identity.py"))
    with sa.create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql(f"create table epc_captured_product (id integer primary key, source_id text, category_code text, code text, snapshot {storage})")
        conn.exec_driver_sql("create table epc_1688_mapping (product_id text, payload text)")
        conn.exec_driver_sql("insert into epc_1688_mapping values ('1', '{}')")
        conn.exec_driver_sql("create table epc_1688_source (product_id text, outer_id text, sku_links text)")
        conn.exec_driver_sql("insert into epc_1688_source values ('1', 'A', '[]')")
        conn.exec_driver_sql("insert into epc_captured_product values(1, '1', 'X', 'A', ?)", (json.dumps(snapshot("A")),))
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
            assert conn.exec_driver_sql("select count(*) from epc_product_code_owner").scalar() == 3
            assert conn.exec_driver_sql("select original_price from epc_captured_product_sku where id=1").scalar() == 1.25
            migration["downgrade"]()
            assert not sa.inspect(conn).has_table("epc_captured_product_sku")


@pytest.mark.asyncio
async def test_spec_only_rename_and_external_drift(db):
    from app.plugin.module_product.library.identity import detect_archive_drift

    data = service.ProductEdit(**await service.detail(db, 1))
    data.variants[1].new_code = "CUSTOM"
    await service.edit_product(db, 1, data)
    assert (await q.get_by_sku_code(db, "A-02"))["historical_match"]
    db.add(SourceModel(product_id="1", sys_item_id=100, outer_id="A", source_url="test", sku_links=[{"source_sku_id": "12", "sku_outer_id": "CUSTOM"}]))
    await db.flush()
    await detect_archive_drift(db, {100: "Z"}, {100: {1001: "CUSTOM"}})
    with pytest.raises(CustomException):
        await q.require_purchase_sku(db, "A-01")


@pytest.mark.asyncio
async def test_max_tier_only_for_missing_or_zero_cost(db, monkeypatch):
    from unittest.mock import AsyncMock
    from app.plugin.module_product.dianxiaomi import listing
    from app.plugin.module_product.library.identity import sku_cost

    data = snapshot("C")
    data["price_tiers"] = [{"price": value} for value in ("9", "0", "15.50", None, "NaN", "12")]
    data["sku"]["variants"].append(dict(sku_code="C-03", spec_key="灰", price="0.00"))
    product = CapturedProduct(source_id="3", source_url="test", title="样品", category_code="X",
                              sequence=3, code="C", snapshot=data)
    db.add(product)
    await db.flush()
    await register_product(db, product)
    assert [v["cost"] for v in (await service.detail(db, product.id))["variants"]] == [1.25, 15.5, 15.5]
    assert [s["original_price"] for s in (await q.get_by_product_code(db, "C"))["skus"]] == [
        Decimal("1.25"), Decimal("15.50"), Decimal("15.50")]
    monkeypatch.setattr(listing, "formal_product", AsyncMock(return_value=None))
    monkeypatch.setattr(listing, "listing_source_snapshot", AsyncMock(return_value=data))
    facts = await listing.listing_facts(None, db, product.id, True)
    assert [Decimal(x["supply_price_cny"]) for x in facts[1]] == [Decimal("31.25"), Decimal("45.50"), Decimal("45.50")]
    assert data["sku"]["variants"][2]["price"] == "0.00"
    assert sku_cost(0, {"price_tiers": [{"price": "-1"}, {"price": "0"}]}) is None
