import pytest
from unittest.mock import AsyncMock
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from pydantic import ValidationError

from app.core.exceptions import CustomException
from app.plugin.module_product.dianxiaomi import category_mapping as service
from tests.conftest import _app


def test_routes():
    paths = _app.openapi()["paths"]["/product/dianxiaomi/workflow/category-mappings"]
    assert paths["get"]["security"] and paths["put"]["security"]


def test_only_category_fields():
    assert set(service.Rule.model_fields) == {"code", "path", "leaf_id", "enabled", "platform"}
    with pytest.raises(ValidationError):
        service.Rule(code="A", enabled=True, path="甲 > ")


@pytest.mark.asyncio
async def test_mapping_roundtrip(monkeypatch):
    monkeypatch.setattr(service, "categories", AsyncMock(return_value=[{"code": "A"}, {"code": "B"}]))
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(service.CategoryMapping.__table__.create)
        await conn.run_sync(service.CategoryCatalog.__table__.create)
    async with AsyncSession(engine) as db:
        rule = service.Rule(code="A", enabled=True, path="甲＞乙")
        await service.save(db, [rule])
        assert (await service.rules(db, "A"))["A"]["path"] == "甲 > 乙"
        with pytest.raises(CustomException):
            await service.save(db, [rule, rule])
        with pytest.raises(CustomException):
            await service.save(db, [rule.model_copy(update={"code":"C"})])
        other = service.Rule(code="A", platform="coupang", enabled=True, path="가 > 나")
        await service.save(db, [other])
        with pytest.raises(CustomException):
            await service.save(db, [rule, other])
        assert (await service.rules(db, "A"))["A"]["path"] == "甲 > 乙"
        assert (await service.read_all(db, "coupang"))[0]["path"] == "가 > 나"
        with pytest.raises(ValidationError):
            service.Rule(code="A", platform="invalid", enabled=True, path="甲 > 乙")
        rule.enabled = False
        await service.save(db, [rule])
        assert not await service.rules(db, "A")
        items = await service.read_all(db)
        assert items[0]["enabled"] is False and items[1] == {"code":"B"}
        assert (await service.rules(db, "A", platform="coupang"))["A"]["path"] == other.path
        nodes = {"1": ["0","家居",False], "2":["1","灯具",True]}
        await service.apply_catalog(db, "test", nodes)
        await service.save(db, [service.Rule(code="B", leaf_id="2", enabled=True)])
        await service.apply_catalog(db, "next", {**nodes, "3": ["1", "桌椅", True]})
        pair = [service.Rule(code="B", leaf_id=i, enabled=True) for i in ("2", "3")]
        await service.save(db, pair)
        choices = (await service.rules(db, "B"))["B"]["choices"]
        assert [item["leaf_id"] for item in choices] == ["2", "3"]
        with pytest.raises(CustomException):
            await service.save(db, [pair[0], pair[1].model_copy(update={"enabled": False})])
        await service.save(db, pair[:1])
        result = (await service.rules(db,"B"))["B"]
        assert len(result["choices"]) == 1
        assert result["path"] == "家居 > 灯具" and result["leaf_id"] == "2"
        with pytest.raises(CustomException):
            await service.save(db,[service.Rule(code="A",leaf_id="1",enabled=True)])
        with pytest.raises(CustomException):
            await service.apply_catalog(db,"invalid",{"3":["99","灯具",True]})
        assert (await service.catalog_data(db))["key"] == "next"
        await db.rollback()
    await engine.dispose()


@pytest.mark.parametrize(("index", "choices", "selected", "expected"), [
    (0, ["Color", "Diameter", "Ships From"], [], 0),
    (1, ["Color", "Diameter", "Ships From"], ["Color"], 1),
    (1, ["Diameter", "Ships From"], ["Color"], 0),
    (1, ["Color"], ["Color"], None),
])
def test_topic_position(index, choices, selected, expected):
    pytest.importorskip("playwright.async_api")
    from app.plugin.infra.crawler.product_jobs.aliexpress_pending import topic_position
    from app.plugin.module_product.dianxiaomi_workflow import ListingIncomplete
    if expected is None:
        with pytest.raises(ListingIncomplete):
            topic_position(index, choices, selected)
    else:
        assert topic_position(index, choices, selected) == expected


def test_category_choice_is_restricted_to_configured_ids():
    from types import SimpleNamespace
    from app.plugin.module_product.dianxiaomi.listing import selected_category

    choices = [{"leaf_id": "2", "path": "甲"}, {"leaf_id": "3", "path": "乙"}]
    message = SimpleNamespace(content='{"leaf_id":3,"path":"错误"}')
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    assert selected_category(response, choices) == choices[1]
    for content in ('{}', '{"leaf_id":"4"}', '{"leaf_id":null}', 'invalid'):
        message.content = content
        with pytest.raises(CustomException):
            selected_category(response, choices)
