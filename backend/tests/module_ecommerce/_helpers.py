"""电商 cost A 类测试共享helpers（DB 测试用；全程不 commit，退出回滚）。"""

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.system.dict.model import DictDataModel, DictTypeModel
from app.plugin.module_ecommerce.cost.model import DICT_TYPE_APPORTION, DICT_TYPE_FIXED
from app.plugin.module_ecommerce.store.model import (
    BUSINESS_TYPE_SELF,
    StoreModel,
    StoreTagModel,
    TagModel,
)

APPORTION_VALUES = [
    "warehouse_rent", "office_rent", "shared_salary", "project_salary",
    "utilities", "mold_fee", "system_service", "other",
]
FIXED_VALUES = ["promotion_fee", "platform_commission", "platform_annual_fee"]
DISABLED_VALUE = "dingtalk_approval"  # 钉钉审批：留字典项但停用，本轮不可选


async def seed_cost_dict(db: AsyncSession) -> None:
    """插两个字典类型 + 12 项（11 启用 + 1 停用），供 _resolve_nature 定性质。"""
    types = {}
    for code, name in ((DICT_TYPE_APPORTION, "分摊类成本"), (DICT_TYPE_FIXED, "店铺固定成本")):
        t = DictTypeModel(dict_name=name, dict_type=code, status=0)
        db.add(t)
        await db.flush()
        types[code] = t.id
    rows = [(v, DICT_TYPE_APPORTION, 0) for v in APPORTION_VALUES]
    rows += [(v, DICT_TYPE_FIXED, 0) for v in FIXED_VALUES]
    rows += [(DISABLED_VALUE, DICT_TYPE_APPORTION, 1)]
    for i, (value, dtype, status) in enumerate(rows):
        db.add(DictDataModel(
            dict_type=dtype, dict_type_id=types[dtype], dict_value=value,
            dict_label=value, dict_sort=i, status=status,
        ))
    await db.flush()


async def make_tag(
    db: AsyncSession, name: str, business_type: str = BUSINESS_TYPE_SELF, *, is_system: bool = False,
) -> TagModel:
    obj = TagModel(tag_name=name, business_type=business_type, is_system=is_system, status=0)
    db.add(obj)
    await db.flush()
    return obj


async def make_store(db: AsyncSession, code: str, *, name: str | None = None) -> StoreModel:
    obj = StoreModel(kuaimai_shop_id=code, store_name=name or f"店{code}", platform="P", status=0)
    db.add(obj)
    await db.flush()
    return obj


async def bind(db: AsyncSession, store: StoreModel, tags: list[TagModel]) -> None:
    """直接写关联表（setup 用，不走服务级联）。"""
    for t in tags:
        db.add(StoreTagModel(store_id=store.id, tag_id=t.id))
    await db.flush()


def fixed_provider(table: dict[int, Decimal]):
    """把一张写死的销售额表包成 RevenueProvider，供分摊/幂等测试注入（不碰真销售额公式）。"""
    async def _provider(db: AsyncSession, month: str) -> dict[int, Decimal]:
        return dict(table)
    return _provider


def allocation_tuples(rows) -> set[tuple]:
    """业务四元组集合（幂等只对这四元组，物理删插会换 id/uuid/时间戳）。"""
    return {(r.cost_month, r.cost_detail_id, r.store_id, r.allocated_amount) for r in rows}