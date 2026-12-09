"""成本分摊尺与销售额 mock seam（2026-11-21 AW 轮，CONTEXT.md「分摊」「销售额 mock seam」）。

分摊：tag 组内按各店当月销售额占比，精确到分、余数归组内收入最大店（并列取 store_id 最小）、Σ份额=总额。
组内全 0 按店数均分（余数归最小 id）；个别店 0 算 0。**不走见位进分**，也不 import logistics 的 _apportion
（它分母 0 返回全 0，口径相反）。

销售额本轮用 mock：分摊只依赖 RevenueProvider 接口，利润轮对接真销售额时只换这一个函数。
"""

from collections.abc import Awaitable, Callable
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException

from ..common.numbers import MONEY_QUANT, round_cent
from ..store.model import StoreModel, StoreTagModel
from .model import NATURE_APPORTION, NATURE_FIXED, CostAllocationModel, CostDetailModel

# 销售额提供者：(db, 月份) -> {store_id: 销售额}。利润轮只换实现，分摊代码不动。
RevenueProvider = Callable[[AsyncSession, str], Awaitable[dict[int, Decimal]]]

_ZERO = Decimal("0.00")


async def mock_revenue_provider(db: AsyncSession, month: str) -> dict[int, Decimal]:
    """本轮临时销售额：给每家未删除店铺一个**确定的合成正值**（不含真实店名/平台/真实金额）。

    业务方定「先做费用模块，销售额用随机数据 mock 一下，后面对接后再修改」。这里用 store_id 做一个
    确定性的合成函数（不是真随机，保证重摊幂等），让分摊演示能看出占比差异；未列店回落 0.00。
    利润轮对接真销售额（订单/审批/Excel 按店混合）时整函数替换，见设计文档 §11 挂账。
    """
    ids = (await db.execute(select(StoreModel.id).where(StoreModel.is_deleted.is_(False)))).scalars().all()
    return {sid: Decimal(1000 + (sid * 137) % 9000).quantize(MONEY_QUANT) for sid in ids}


def apportion_by_revenue(total: Decimal, revenues: dict[int, Decimal]) -> dict[int, Decimal]:
    """纯函数：把 total 按 revenues 占比分到各店，精确到分、余数归收入最大店（并列取最小 id）。

    空 dict 报错（组内无店）；分母>0 各店 round_cent(total*rev/Σ) 后余数补收入最大店；
    分母=0 按店数均分（截断到分）余数归最小 id。Σ份额 == total。
    """
    if not revenues:
        raise CustomException(msg="分摊组内没有店铺，无法分摊")
    if any(revenue < 0 for revenue in revenues.values()):
        raise CustomException(msg="分摊组中有店铺的真实交易额为负，无法分摊")
    denominator = sum(revenues.values(), _ZERO)
    if denominator > 0:
        shares = {sid: round_cent(total * rev / denominator) for sid, rev in revenues.items()}
        target = max(revenues, key=lambda sid: (revenues[sid], -sid))
    else:
        n = len(revenues)
        base = (total / n).quantize(MONEY_QUANT, rounding=ROUND_DOWN)
        shares = {sid: base for sid in revenues}
        target = min(revenues)
    remainder = total - sum(shares.values(), _ZERO)
    shares[target] += remainder
    if any(share < 0 for share in shares.values()):
        raise CustomException(msg="分摊结果出现负数，请核对费用金额和交易额")
    return shares


async def reallocate_month(
    auth: AuthSchema,
    db: AsyncSession,
    month: str,
    *,
    revenue_provider: RevenueProvider = mock_revenue_provider,
) -> None:
    """覆盖式重摊某月：物理删该月旧分摊 → 按明细 id 升序重建（幂等）。

    固定类落单行（store_id=归属店、金额=本期全额）；分摊类取 tag 组内店铺（不过滤停用）逐条 apportion。
    与录入同事务调用：空组报错时明细一起回滚。
    """
    await db.execute(delete(CostAllocationModel).where(CostAllocationModel.cost_month == month))

    details = (
        await db.execute(
            select(CostDetailModel)
            .where(CostDetailModel.cost_month == month, CostDetailModel.is_deleted.is_(False))
            .order_by(CostDetailModel.id.asc())
        )
    ).scalars().all()

    revenues = await revenue_provider(db, month)

    for detail in details:
        if detail.nature == NATURE_FIXED:
            db.add(CostAllocationModel(
                cost_month=month, cost_detail_id=detail.id,
                store_id=detail.store_id, allocated_amount=detail.amount,
            ))
            continue
        if detail.nature != NATURE_APPORTION:
            raise CustomException(msg=f"成本明细 {detail.id} 性质未知：{detail.nature}")
        store_ids = (
            await db.execute(
                select(StoreModel.id)
                .join(StoreTagModel, StoreTagModel.store_id == StoreModel.id)
                .where(StoreTagModel.tag_id == detail.tag_id, StoreModel.is_deleted.is_(False))
                .order_by(StoreModel.id.asc())
            )
        ).scalars().all()
        group_revenues = {sid: revenues.get(sid, _ZERO) for sid in store_ids}
        shares = apportion_by_revenue(detail.amount, group_revenues)
        for sid, amount in shares.items():
            db.add(CostAllocationModel(
                cost_month=month, cost_detail_id=detail.id, store_id=sid, allocated_amount=amount,
            ))
    await db.flush()