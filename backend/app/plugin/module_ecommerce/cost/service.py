"""间接成本明细服务（2026-11-21 AW 轮）。

录入 → 金额闸 → 字典定性质 → 归属闸 → 分期生成 N 条月度明细 → 同事务覆盖式重摊各涉及月。
增/删/改都自动重摊（幂等）；销售额本轮走 mock seam，利润轮只换 revenue_provider。
"""

from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema, PageResultSchema
from app.core.exceptions import CustomException
from app.modules.system.dict.model import DictDataModel
from app.utils.common_util import search_to_dict, uuid4_str

from ..common.import_batch.service import validate_month
from ..common.numbers import over_cent
from ..store.crud import StoreCRUD, TagCRUD
from ..store.model import BUSINESS_TYPE_SELF
from .allocation import RevenueProvider, mock_revenue_provider, reallocate_month
from .crud import CostAllocationCRUD, CostDetailCRUD
from .installment import add_months, split_installments
from .model import (
    COST_TYPE_OTHER,
    DICT_TYPE_APPORTION,
    DICT_TYPE_FIXED,
    NATURE_APPORTION,
    NATURE_FIXED,
    CostDetailModel,
)
from .schema import (
    CostAllocationOutSchema,
    CostAllocationQueryParam,
    CostDetailCreateSchema,
    CostDetailOutSchema,
    CostDetailQueryParam,
    CostDetailUpdateSchema,
)


class CostDetailService:
    """间接成本明细 + 分摊服务层"""

    def __init__(
        self, auth: AuthSchema, db: AsyncSession, *, revenue_provider: RevenueProvider = mock_revenue_provider,
    ) -> None:
        self.auth = auth
        self.db = db
        self.revenue_provider = revenue_provider

    # ── 查询 ────────────────────────────────────────────────────────────

    async def detail(self, id: int) -> CostDetailOutSchema:
        obj = await CostDetailCRUD(self.auth, self.db).get(id=id)
        if not obj:
            raise CustomException(msg="该成本明细不存在")
        return CostDetailOutSchema.model_validate(obj)

    async def page(
        self,
        page_no: int,
        page_size: int,
        search: CostDetailQueryParam | None = None,
        order_by: list[dict[str, str]] | None = None,
    ) -> PageResultSchema[CostDetailOutSchema]:
        offset = (page_no - 1) * page_size
        return await CostDetailCRUD(self.auth, self.db).page(
            offset=offset,
            limit=page_size,
            order_by=order_by or [{"cost_month": "desc"}, {"id": "asc"}],
            search=search_to_dict(search, {}),
            out_schema=CostDetailOutSchema,
        )

    async def allocation_page(
        self,
        page_no: int,
        page_size: int,
        search: CostAllocationQueryParam | None = None,
        order_by: list[dict[str, str]] | None = None,
    ) -> PageResultSchema[CostAllocationOutSchema]:
        offset = (page_no - 1) * page_size
        return await CostAllocationCRUD(self.auth, self.db).page(
            offset=offset,
            limit=page_size,
            order_by=order_by or [{"store_id": "asc"}, {"id": "asc"}],
            search=search_to_dict(search, {}),
            out_schema=CostAllocationOutSchema,
        )

    # ── 校验 ────────────────────────────────────────────────────────────

    async def _resolve_nature(self, cost_type: str) -> str:
        """按两个字典类型定性质（录入快照）。字典里查不到或已停用 → 拒收。"""
        rows = (
            await self.db.execute(
                select(DictDataModel.dict_value, DictDataModel.dict_type).where(
                    DictDataModel.dict_type.in_([DICT_TYPE_APPORTION, DICT_TYPE_FIXED]),
                    DictDataModel.status == 0,
                    DictDataModel.is_deleted.is_(False),
                )
            )
        ).all()
        nature_by_value = {
            value: (NATURE_APPORTION if dtype == DICT_TYPE_APPORTION else NATURE_FIXED)
            for value, dtype in rows
        }
        nature = nature_by_value.get(cost_type)
        if nature is None:
            raise CustomException(msg=f"成本类型不存在或已停用：{cost_type}")
        return nature

    async def _validate_ownership(self, nature: str, store_id: int | None, tag_id: int | None) -> None:
        """归属闸：分摊类必选自营负责人（store 空）；固定类必选一家店（tag 空）。"""
        if nature == NATURE_APPORTION:
            if store_id is not None:
                raise CustomException(msg="分摊类成本不能指定店铺，请改选负责人或「自营」归集 tag")
            if tag_id is None:
                raise CustomException(msg="分摊类成本必须指定负责人或「自营」归集 tag")
            tag = await TagCRUD(self.auth, self.db).get(id=tag_id)
            if not tag:
                raise CustomException(msg=f"负责人不存在：{tag_id}")
            if tag.business_type != BUSINESS_TYPE_SELF:
                raise CustomException(msg="代发负责人不可选：分摊成本只能归集到自营负责人")
        else:
            if tag_id is not None:
                raise CustomException(msg="店铺固定成本不能指定负责人，请改选店铺")
            if store_id is None:
                raise CustomException(msg="店铺固定成本必须指定一家店铺")
            store = await StoreCRUD(self.auth, self.db).get(id=store_id)
            if not store:
                raise CustomException(msg=f"店铺不存在：{store_id}")

    def _validate_amount(self, amount: Decimal) -> None:
        if amount <= 0:
            raise CustomException(msg="成本金额必须为正数（负数应进收入侧）")
        if over_cent(amount):
            raise CustomException(msg=f"成本金额最多写到分（2 位小数），收到 {amount}，请改成正确的金额")

    async def _build_group(self, data: CostDetailCreateSchema, group: str) -> tuple[list[CostDetailModel], list[str]]:
        """校验 + 分期生成 N 条明细落库，返回 (明细列表, 涉及月份列表)。"""
        month = validate_month(data.cost_month, field_name="成本月份")
        self._validate_amount(data.amount)
        nature = await self._resolve_nature(data.cost_type)
        if data.cost_type == COST_TYPE_OTHER and not (data.remark or "").strip():
            raise CustomException(msg="成本类型选「其他」时备注必填")
        await self._validate_ownership(nature, data.store_id, data.tag_id)

        splits = split_installments(data.amount, data.periods)
        crud = CostDetailCRUD(self.auth, self.db)
        objs: list[CostDetailModel] = []
        months: list[str] = []
        for index, amount in enumerate(splits):
            period_month = add_months(month, index)
            months.append(period_month)
            obj = await crud.create(data={
                "installment_group": group,
                "cost_month": period_month,
                "period_index": index + 1,
                "periods": data.periods,
                "total_amount": data.amount,
                "amount": amount,
                "cost_type": data.cost_type,
                "nature": nature,
                "store_id": data.store_id,
                "tag_id": data.tag_id,
                "source": "manual",
                "remark": data.remark,
            })
            objs.append(obj)
        return objs, months

    async def _reallocate(self, months: list[str] | set[str]) -> None:
        for month in sorted(set(months)):
            await reallocate_month(self.auth, self.db, month, revenue_provider=self.revenue_provider)

    # ── 增删改 ──────────────────────────────────────────────────────────

    async def create(self, data: CostDetailCreateSchema) -> CostDetailOutSchema:
        objs, months = await self._build_group(data, uuid4_str())
        await self._reallocate(months)
        return CostDetailOutSchema.model_validate(objs[0])

    async def update(self, id: int, data: CostDetailUpdateSchema) -> CostDetailOutSchema:
        obj = await CostDetailCRUD(self.auth, self.db).get(id=id)
        if not obj:
            raise CustomException(msg="更新失败，该成本明细不存在")
        group = obj.installment_group
        old_months = (
            await self.db.execute(
                select(CostDetailModel.cost_month).where(CostDetailModel.installment_group == group)
            )
        ).scalars().all()
        # 整组重建：物理删旧明细（分摊行随各月重摊清掉），按新参数再生成 N 条。
        await self.db.execute(delete(CostDetailModel).where(CostDetailModel.installment_group == group))
        await self.db.flush()
        objs, new_months = await self._build_group(data, group)
        await self._reallocate(set(old_months) | set(new_months))
        return CostDetailOutSchema.model_validate(objs[0])

    async def delete(self, ids: list[int]) -> None:
        if not ids:
            raise CustomException(msg="删除失败，删除对象不能为空")
        objs = (
            await self.db.execute(select(CostDetailModel).where(CostDetailModel.id.in_(ids)))
        ).scalars().all()
        missing = sorted(set(ids) - {o.id for o in objs})
        if missing:
            raise CustomException(msg=f"删除失败，成本明细不存在：{missing}")
        groups = {o.installment_group for o in objs}
        # 整组删：把选中明细所在的整个分期组都删掉，重摊受影响各月。
        months = (
            await self.db.execute(
                select(CostDetailModel.cost_month).where(CostDetailModel.installment_group.in_(groups))
            )
        ).scalars().all()
        await self.db.execute(delete(CostDetailModel).where(CostDetailModel.installment_group.in_(groups)))
        await self.db.flush()
        await self._reallocate(months)

    async def allocate(self, month: str) -> None:
        """手工重摊某月（幂等）。"""
        normalized = validate_month(month, field_name="成本月份")
        await reallocate_month(self.auth, self.db, normalized, revenue_provider=self.revenue_provider)