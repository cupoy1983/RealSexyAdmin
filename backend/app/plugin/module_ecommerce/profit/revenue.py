from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CustomException

from ..common.import_batch.model import BATCH_STATUS_CONFIRMED, FILE_CATEGORY_ORDER, ImportBatchModel
from ..cost.allocation import apportion_by_revenue
from ..cost.model import NATURE_APPORTION, NATURE_FIXED, CostDetailModel
from ..order.model import OrderDetailModel, OrderModel
from ..store.model import BUSINESS_TYPE_SELF, StoreModel, StoreTagModel, TagModel
from .service import approval_profit_month

ZERO = Decimal("0.00")


async def monthly_allocation(db: AsyncSession, month: str, confirmed: bool = False) -> dict:
    """按同一份已确认订单和审批金额预览收入，人工核对后实时分摊。"""
    memberships = (await db.execute(
        select(StoreModel.id, StoreModel.store_name, TagModel.id)
        .join(StoreTagModel, StoreTagModel.store_id == StoreModel.id)
        .join(TagModel, TagModel.id == StoreTagModel.tag_id)
        .where(
            StoreModel.is_deleted.is_(False), TagModel.is_deleted.is_(False),
            TagModel.business_type == BUSINESS_TYPE_SELF, TagModel.is_system.is_(False),
        )
    )).all()
    stores = {store_id: name for store_id, name, _ in memberships}
    groups = defaultdict(set)
    for store_id, _, tag_id in memberships:
        groups[tag_id].add(store_id)

    batch = await db.scalar(select(ImportBatchModel).where(
        ImportBatchModel.file_category == FILE_CATEGORY_ORDER,
        ImportBatchModel.batch_month == month, ImportBatchModel.is_deleted.is_(False),
    ))
    blockers = []
    order_revenue = {}
    if batch is None or batch.status != BATCH_STATUS_CONFIRMED:
        blockers.append("该月订单批次尚未确认")
    else:
        order_revenue = dict((await db.execute(
            select(OrderModel.store_id, func.sum(OrderModel.buyer_paid_amount - OrderModel.refund_amount))
            .where(OrderModel.import_batch_id == batch.batch_no, OrderModel.is_deleted.is_(False))
            .group_by(OrderModel.store_id)
        )).all())
        marked_order = await db.scalar(select(OrderModel.id).where(
            OrderModel.import_batch_id == batch.batch_no,
            OrderModel.is_deleted.is_(False),
            OrderModel.is_shua_order.is_(True),
            OrderModel.store_id.in_(stores.keys()),
        ).limit(1))
        if marked_order is not None:
            blockers.append("有已标记的刷单订单，待接通扣减后才能分摊")
    approvals = await approval_profit_month(db, month)
    receipt_revenue = {
        row["store_id"]: Decimal(row["amounts"].get("dingtalk_revenue", "0"))
        for row in approvals["stores"]
    }
    if approvals["pending_count"].get("dingtalk_revenue"):
        blockers.append("有钉钉收款尚未匹配自营店铺")
    if approvals["malformed_approval_count"]:
        blockers.append("有审批金额明细无法读取")
    if approvals["pending_count"].get("principal_pending_reconciliation"):
        blockers.append("有销量权重本金待核对")
    if not stores:
        blockers.append("该月没有可分摊的自营店铺")

    revenues = {
        store_id: order_revenue.get(store_id, ZERO) + receipt_revenue.get(store_id, ZERO)
        for store_id in stores
    }
    if any(value < 0 for value in revenues.values()):
        blockers.append("有店铺交易额为负，请先核对收入")
    warehouse_total = Decimal(approvals["totals"].get("warehouse_fee", "0"))
    warehouse_shares = {}
    cost_shares = defaultdict(Decimal)
    fee_shares = defaultdict(lambda: defaultdict(Decimal))
    if confirmed:
        if blockers:
            raise CustomException(msg="、".join(blockers))
        warehouse_shares = apportion_by_revenue(warehouse_total, revenues)
        details = (await db.scalars(select(CostDetailModel).where(
            CostDetailModel.cost_month == month, CostDetailModel.is_deleted.is_(False),
        ))).all()
        for detail in details:
            if detail.nature == NATURE_FIXED:
                if detail.store_id in stores:
                    cost_shares[detail.store_id] += detail.amount
                    fee_shares[detail.store_id][detail.cost_type] += detail.amount
            elif detail.nature == NATURE_APPORTION:
                group = groups.get(detail.tag_id)
                if not group:
                    tag = await db.get(TagModel, detail.tag_id) if detail.tag_id is not None else None
                    if not tag or tag.is_deleted or not tag.is_system or tag.business_type != BUSINESS_TYPE_SELF:
                        raise CustomException(msg="有成本明细的负责人组没有可分摊的自营店铺")
                    group = stores.keys()
                for store_id, share in apportion_by_revenue(
                    detail.amount, {store_id: revenues[store_id] for store_id in group},
                ).items():
                    cost_shares[store_id] += share
                    fee_shares[store_id][detail.cost_type] += share
            else:
                raise CustomException(msg="有成本明细性质无法识别")
    return {
        "month": month,
        "blockers": blockers,
        "warehouse_total": str(warehouse_total),
        "calculated": confirmed,
        "stores": [
            {
                "store_id": store_id, "store_name": stores[store_id],
                "order_revenue": str(order_revenue.get(store_id, ZERO)) if batch and batch.status == BATCH_STATUS_CONFIRMED else None,
                "dingtalk_revenue": str(receipt_revenue.get(store_id, ZERO)),
                "actual_revenue": str(revenues[store_id]) if confirmed else None,
                "warehouse_share": str(warehouse_shares[store_id]) if confirmed else None,
                "cost_share": str(cost_shares.get(store_id, ZERO)) if confirmed else None,
                "fee_shares": {code: str(value) for code, value in fee_shares[store_id].items()},
            }
            for store_id in sorted(stores)
        ],
    }


COST_ACCOUNTS = {
    "promotion_fee": "推广费",
    "platform_commission": "平台佣金",
    "platform_annual_fee": "平台年费分摊",
    "warehouse_rent": "仓库租金",
    "shared_salary": "公摊工资",
    "system_service": "系统服务费",
    "mold_fee": "模具费",
    "office_rent": "办公室租金",
    "project_salary": "项目工资",
    "utilities": "水电费",
}


async def monthly_cost_matrix(db: AsyncSession, report: dict) -> dict:
    """生成已确认订单成本、账单运费和已录费用的店铺月度科目行。"""
    month = report["month"]
    store_ids = [store["store_id"] for store in report["stores"]]
    start = datetime.strptime(month, "%Y-%m")
    end = datetime(start.year + (start.month == 12), start.month % 12 + 1, 1)
    confirmed_order = (
        ImportBatchModel.file_category == FILE_CATEGORY_ORDER,
        ImportBatchModel.status == BATCH_STATUS_CONFIRMED,
        ImportBatchModel.is_deleted.is_(False),
        OrderModel.is_deleted.is_(False),
        OrderModel.store_id.in_(store_ids),
    )
    system_cost = dict((await db.execute(
        select(OrderModel.store_id, func.sum(OrderModel.shipped_cost_amount - OrderModel.return_cost_amount))
        .join(ImportBatchModel, ImportBatchModel.batch_no == OrderModel.import_batch_id)
        .where(*confirmed_order, ImportBatchModel.batch_month == month)
        .group_by(OrderModel.store_id)
    )).all())
    freight = dict((await db.execute(
        select(OrderModel.store_id, func.sum(OrderDetailModel.freight_cost))
        .join(OrderModel, OrderModel.id == OrderDetailModel.order_id)
        .join(ImportBatchModel, ImportBatchModel.batch_no == OrderModel.import_batch_id)
        .where(
            *confirmed_order, OrderDetailModel.is_deleted.is_(False),
            OrderDetailModel.ship_time >= start, OrderDetailModel.ship_time < end,
            OrderDetailModel.freight_cost.is_not(None),
        )
        .group_by(OrderModel.store_id)
    )).all())
    details = (await db.scalars(select(CostDetailModel).where(
        CostDetailModel.cost_month == month, CostDetailModel.is_deleted.is_(False),
    ))).all()
    fixed = defaultdict(lambda: defaultdict(Decimal))
    waiting = defaultdict(Decimal)
    all_codes = set(COST_ACCOUNTS)
    for detail in details:
        all_codes.add(detail.cost_type)
        if detail.nature == NATURE_FIXED and detail.store_id in store_ids:
            fixed[detail.cost_type][detail.store_id] += detail.amount
        elif detail.nature == NATURE_APPORTION and not report["calculated"]:
            waiting[detail.cost_type] += detail.amount

    def row(key: str, label: str, amounts: dict[int, Decimal], pending: Decimal = ZERO) -> dict:
        return {
            "key": key, "label": label, "pending": str(pending),
            "total": str(sum(amounts.values(), ZERO)),
            "amounts": {str(store_id): str(amount) for store_id, amount in amounts.items()},
        }

    rows = [
        row("system_revenue", "系统收入", {
            item["store_id"]: Decimal(item["order_revenue"])
            for item in report["stores"] if item["order_revenue"] is not None
        }),
        row("dingtalk_revenue", "钉钉收入", {
            item["store_id"]: Decimal(item["dingtalk_revenue"]) for item in report["stores"]
        }),
        row("system_cost", "系统商品成本", system_cost),
        row("freight", "快递账单运费", freight),
    ]
    order_confirmed = any(item["order_revenue"] is not None for item in report["stores"])
    for item in rows:
        if (item["key"] in {"system_revenue", "system_cost"} and not order_confirmed) or (
            item["key"] == "freight" and not freight
        ):
            item["total"] = None
    if report["calculated"]:
        warehouse = {item["store_id"]: Decimal(item["warehouse_share"]) for item in report["stores"]}
        rows.append(row("warehouse_fee", "仓库费用", warehouse))
    else:
        rows.append(row("warehouse_fee", "仓库费用", {}, Decimal(report["warehouse_total"])))
    for code in [*COST_ACCOUNTS, *sorted(all_codes - COST_ACCOUNTS.keys())]:
        values = (
            {item["store_id"]: Decimal(item["fee_shares"][code])
             for item in report["stores"] if code in item["fee_shares"]}
            if report["calculated"] else fixed[code]
        )
        label = COST_ACCOUNTS.get(code, "其他费用（待归科）" if code == "other" else code)
        rows.append(row(code, label, values, waiting[code]))
    return {"stores": report["stores"], "rows": rows}
