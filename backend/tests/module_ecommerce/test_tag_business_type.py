"""经营类型必选 + 系统归集 tag 保护 + 绑定级联（自动加绑/摘除/改类型级联/禁混绑）。"""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_DROPSHIP, BUSINESS_TYPE_SELF
from app.plugin.module_ecommerce.store.schema import (
    StoreCreateSchema,
    StoreUpdateSchema,
    TagCreateSchema,
    TagUpdateSchema,
)
from app.plugin.module_ecommerce.store.service import StoreService, TagService, ensure_self_tag

from _helpers import make_tag, seed_cost_dict


def test_business_type_required_at_schema() -> None:
    with pytest.raises(ValidationError):
        TagCreateSchema(tag_name="甲")  # 缺 business_type
    with pytest.raises(ValidationError):
        TagCreateSchema(tag_name="甲", business_type="别的")  # 非两值


def test_system_tag_protected(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            sys_tag = await ensure_self_tag(ec_auth, db)
            svc = TagService(ec_auth, db)
            for patch in (
                TagUpdateSchema(tag_name="改名"),
                TagUpdateSchema(status=1),
                TagUpdateSchema(business_type=BUSINESS_TYPE_DROPSHIP),
            ):
                with pytest.raises(CustomException):
                    await svc.update(sys_tag.id, patch)
            with pytest.raises(CustomException):
                await svc.delete([sys_tag.id])
            # 备注可改
            out = await svc.update(sys_tag.id, TagUpdateSchema(description="只改备注"))
            assert out.description == "只改备注"
            assert out.is_system is True

    asyncio.run(scenario())


def test_reserved_name_cannot_be_created(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            with pytest.raises(CustomException):
                await TagService(ec_auth, db).create(TagCreateSchema(tag_name="自营", business_type=BUSINESS_TYPE_SELF))

    asyncio.run(scenario())


def test_bind_self_auto_adds_and_unbind_removes(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            await seed_cost_dict(db)
            personal = await make_tag(db, "甲", BUSINESS_TYPE_SELF)
            svc = StoreService(ec_auth, db)
            out = await svc.create(StoreCreateSchema(
                kuaimai_shop_id="S1", store_name="店1", platform="P", tag_ids=[personal.id],
            ))
            assert any(t.is_system for t in out.tags)  # 自动加绑归集 tag

            out2 = await svc.update(out.id, StoreUpdateSchema(tag_ids=[]))
            assert not any(t.is_system for t in out2.tags)  # 解绑最后一个自营负责人 → 摘除

    asyncio.run(scenario())


def test_dropship_does_not_add_system_tag(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            drop = await make_tag(db, "乙", BUSINESS_TYPE_DROPSHIP)
            out = await StoreService(ec_auth, db).create(StoreCreateSchema(
                kuaimai_shop_id="S2", store_name="店2", platform="P", tag_ids=[drop.id],
            ))
            assert not any(t.is_system for t in out.tags)

    asyncio.run(scenario())


def test_mixed_binding_rejected(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            self_tag = await make_tag(db, "甲", BUSINESS_TYPE_SELF)
            drop_tag = await make_tag(db, "乙", BUSINESS_TYPE_DROPSHIP)
            with pytest.raises(CustomException):
                await StoreService(ec_auth, db).create(StoreCreateSchema(
                    kuaimai_shop_id="S3", store_name="店3", platform="P", tag_ids=[self_tag.id, drop_tag.id],
                ))

    asyncio.run(scenario())


def test_type_change_to_dropship_cascades_removal(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            personal = await make_tag(db, "甲", BUSINESS_TYPE_SELF)
            store_svc = StoreService(ec_auth, db)
            out = await store_svc.create(StoreCreateSchema(
                kuaimai_shop_id="S4", store_name="店4", platform="P", tag_ids=[personal.id],
            ))
            assert any(t.is_system for t in out.tags)
            # 负责人改代发 → 其下店铺级联摘除归集 tag
            await TagService(ec_auth, db).update(personal.id, TagUpdateSchema(business_type=BUSINESS_TYPE_DROPSHIP))
            after = await store_svc.detail(out.id)
            assert not any(t.is_system for t in after.tags)

    asyncio.run(scenario())


def test_type_change_causing_mixban_rejected(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            a = await make_tag(db, "甲", BUSINESS_TYPE_SELF)
            b = await make_tag(db, "乙", BUSINESS_TYPE_SELF)
            await StoreService(ec_auth, db).create(StoreCreateSchema(
                kuaimai_shop_id="S5", store_name="店5", platform="P", tag_ids=[a.id, b.id],
            ))
            # 把乙改代发会让该店同时绑自营(甲)+代发(乙) → 拒变更
            with pytest.raises(CustomException):
                await TagService(ec_auth, db).update(b.id, TagUpdateSchema(business_type=BUSINESS_TYPE_DROPSHIP))

    asyncio.run(scenario())