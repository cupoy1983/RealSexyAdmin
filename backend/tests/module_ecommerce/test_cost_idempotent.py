"""覆盖式重摊幂等 + 增删改触发重摊 + 固定类落单行（DB，全程不 commit 退出回滚）。"""

import asyncio
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_ecommerce.cost.allocation import reallocate_month
from app.plugin.module_ecommerce.cost.model import CostAllocationModel, CostDetailModel
from app.plugin.module_ecommerce.cost.schema import CostDetailCreateSchema, CostDetailUpdateSchema
from app.plugin.module_ecommerce.cost.service import CostDetailService
from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF

from _helpers import allocation_tuples, bind, fixed_provider, make_store, make_tag, seed_cost_dict


def test_reallocate_idempotent_and_crud_triggers(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            await seed_cost_dict(db)
            tag = await make_tag(db, "甲", BUSINESS_TYPE_SELF)
            s1 = await make_store(db, "S1")
            s2 = await make_store(db, "S2")
            await bind(db, s1, [tag])
            await bind(db, s2, [tag])
            provider = fixed_provider({s1.id: Decimal(600), s2.id: Decimal(400)})
            svc = CostDetailService(ec_auth, db, revenue_provider=provider)

            out = await svc.create(CostDetailCreateSchema(
                amount=Decimal("100"), cost_month="2026-09", cost_type="warehouse_rent", tag_id=tag.id,
            ))
            rows = (await db.execute(
                select(CostAllocationModel).where(CostAllocationModel.cost_month == "2026-09")
            )).scalars().all()
            assert {r.store_id: r.allocated_amount for r in rows} == {s1.id: Decimal("60.00"), s2.id: Decimal("40.00")}
            first = allocation_tuples(rows)

            # 同月连跑两次：业务四元组集合逐字相等（物理删插只换 id/时间戳）
            await svc.allocate("2026-09")
            again = (await db.execute(
                select(CostAllocationModel).where(CostAllocationModel.cost_month == "2026-09")
            )).scalars().all()
            assert allocation_tuples(again) == first

            # update 跨月：整组重建为 2 期，重摊旧月∪新月
            detail = (await db.execute(
                select(CostDetailModel).where(CostDetailModel.installment_group == out.installment_group)
            )).scalars().first()
            await svc.update(detail.id, CostDetailUpdateSchema(
                amount=Decimal("100"), periods=2, cost_month="2026-09", cost_type="warehouse_rent", tag_id=tag.id,
            ))
            for month, expect in (("2026-09", Decimal("50.00")), ("2026-10", Decimal("50.00"))):
                mrows = (await db.execute(
                    select(CostAllocationModel).where(CostAllocationModel.cost_month == month)
                )).scalars().all()
                assert sum((r.allocated_amount for r in mrows), Decimal(0)) == expect

            # delete 整组：受影响各月分摊清空
            new_detail = (await db.execute(
                select(CostDetailModel).where(CostDetailModel.installment_group == out.installment_group)
            )).scalars().first()
            await svc.delete([new_detail.id])
            left = (await db.execute(
                select(CostAllocationModel).where(CostAllocationModel.cost_month.in_(["2026-09", "2026-10"]))
            )).scalars().all()
            assert left == []

    asyncio.run(scenario())


def test_fixed_cost_lands_single_row(test_client: TestClient, ec_auth) -> None:
    async def scenario() -> None:
        async with async_db_session() as db:
            await seed_cost_dict(db)
            store = await make_store(db, "S3")
            provider = fixed_provider({store.id: Decimal(1000)})
            svc = CostDetailService(ec_auth, db, revenue_provider=provider)
            await svc.create(CostDetailCreateSchema(
                amount=Decimal("88.88"), cost_month="2026-09", cost_type="promotion_fee", store_id=store.id,
            ))
            rows = (await db.execute(
                select(CostAllocationModel).where(CostAllocationModel.cost_month == "2026-09")
            )).scalars().all()
            assert len(rows) == 1
            assert rows[0].store_id == store.id
            assert rows[0].allocated_amount == Decimal("88.88")

    asyncio.run(scenario())


def test_empty_group_rolls_back_detail(test_client: TestClient, ec_auth) -> None:
    """分摊类挂一个没有自营店的 tag → 重摊报错，明细随同事务回滚（不留半截）。"""
    async def scenario() -> None:
        async with async_db_session() as db:
            await seed_cost_dict(db)
            empty_tag = await make_tag(db, "乙", BUSINESS_TYPE_SELF)  # 不绑任何店
            svc = CostDetailService(ec_auth, db, revenue_provider=fixed_provider({}))
            with pytest.raises(CustomException, match="没有店铺"):
                await svc.create(CostDetailCreateSchema(
                    amount=Decimal("100"), cost_month="2026-09", cost_type="warehouse_rent", tag_id=empty_tag.id,
                ))
            # 明细已 flush 但未 commit；重摊报错后整事务回滚，明细与半截分摊一起丢弃
            await db.rollback()
            details = (await db.execute(
                select(CostDetailModel).where(CostDetailModel.cost_month == "2026-09")
            )).scalars().all()
            allocs = (await db.execute(
                select(CostAllocationModel).where(CostAllocationModel.cost_month == "2026-09")
            )).scalars().all()
            assert details == []
            assert allocs == []

    asyncio.run(scenario())