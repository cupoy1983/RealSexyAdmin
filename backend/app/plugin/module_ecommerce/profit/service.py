import unicodedata
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..approval.form import money, purchase_freight_amounts, table_rows
from ..approval.model import ApprovalModel
from ..approval.service import LEGACY_PURCHASE_TEMPLATE, TEMPLATES, approval_fields, in_approval_scope
from ..store.model import BUSINESS_TYPE_SELF, StoreModel, StoreTagModel, TagModel

APPLICATION, RECEIPT, WAREHOUSE, PURCHASE = TEMPLATES
ZERO = Decimal("0.00")
SHOP_PLATFORMS = {
    "希音": "shein",
    "虾皮": "shopee",
}


def normalize(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def shop_parts(platform: str, name: str) -> tuple[str, str]:
    prefix, separator, suffix = name.partition("-")
    normalized_platform = normalize(platform)
    if separator and SHOP_PLATFORMS.get(normalize(prefix), normalize(prefix)) == SHOP_PLATFORMS.get(
        normalized_platform, normalized_platform
    ):
        name = suffix
    return SHOP_PLATFORMS.get(normalized_platform, normalized_platform), normalize(name)


def approval_amounts(template: str, fields: dict) -> list[tuple[str, Decimal]]:
    if template in {PURCHASE, LEGACY_PURCHASE_TEMPLATE}:
        return [("freight", amount) for amount in purchase_freight_amounts(fields)]
    if template == RECEIPT:
        return [("dingtalk_revenue", money(row["收款金额（元）"])) for row in table_rows(fields, "表格")]
    if template == WAREHOUSE:
        return [("warehouse_fee", money(row["合计"])) for row in table_rows(fields, "清单")]
    category = fields.get("支出费用类型")
    if category == "代拍专用":
        return [("dingtalk_direct_cost", money(row["合计"])) for row in table_rows(fields, "采购详单")]
    if category == "推广费用（销量权重）":
        kinds = {"本金": "principal_pending_reconciliation", "佣金": "platform_fee", "运费": "freight"}
        return [
            (kinds.get(row.get("选择本/佣"), "unclassified_expense"), money(row["合计"]))
            for row in table_rows(fields, "详单")
        ]
    account = {
        "推广费用（须转账）": "platform_fee",
        "推广费用（无须转账）": "platform_fee",
        "运费": "freight",
    }.get(category, "unclassified_expense")
    return [(account, money(row["金额"])) for row in table_rows(fields, "费用")]


def approval_shop(template: str, fields: dict, shops: dict[tuple[str, str], list[int]]) -> int | None:
    if template == RECEIPT:
        platform, _, name = (fields.get("成人类目") or "").partition("-")
    elif template == APPLICATION:
        platform = fields.get("平台选择") or ""
        name = next(
            (value for label, value in fields.items()
             if label.endswith("店铺") and normalize(label[:-2]) == normalize(platform)),
            "",
        ) or ""
    else:
        return None
    matches = shops.get(shop_parts(platform, name), [])
    return matches[0] if len(matches) == 1 else None


async def approval_profit_month(db: AsyncSession, month: str) -> dict:
    stores = (await db.scalars(select(StoreModel).where(StoreModel.is_deleted.is_(False)))).all()
    shops = defaultdict(list)
    for store in stores:
        shops[shop_parts(store.platform, store.store_name)].append(store.id)
    self_operated_ids = set(await db.scalars(
        select(StoreTagModel.store_id)
        .join(TagModel, TagModel.id == StoreTagModel.tag_id)
        .where(TagModel.business_type == BUSINESS_TYPE_SELF, TagModel.is_system.is_(False), TagModel.is_deleted.is_(False))
    ))
    approvals = (
        await db.scalars(select(ApprovalModel).where(
            ApprovalModel.accounting_month == month, ApprovalModel.finished_at.is_not(None),
        ))
    ).all()
    approvals = [row for row in approvals if in_approval_scope(row.template_name, approval_fields(row.form))]
    totals = defaultdict(Decimal)
    per_store = defaultdict(lambda: defaultdict(Decimal))
    pending = defaultdict(Decimal)
    pending_count = defaultdict(int)
    malformed = 0
    for approval in approvals:
        fields = {field.get("name") or "": field.get("value") for field in approval.form}
        try:
            amounts = approval_amounts(approval.template_name, fields)
            store_id = None if approval.template_name == WAREHOUSE else approval_shop(
                approval.template_name, fields, shops,
            )
            if not amounts:
                raise ValueError("审批无金额明细")
        except (KeyError, TypeError, ValueError, InvalidOperation):
            malformed += 1
            continue
        for account, amount in amounts:
            totals[account] += amount
            if account in {"warehouse_fee", "principal_pending_reconciliation", "unclassified_expense"} or store_id not in self_operated_ids:
                pending[account] += amount
                if amount != 0:
                    pending_count[account] += 1
            else:
                per_store[store_id][account] += amount
    return {
        "month": month,
        "approval_count": len(approvals),
        "malformed_approval_count": malformed,
        "totals": {k: str(v) for k, v in totals.items()},
        "pending": {k: str(v) for k, v in pending.items()},
        "pending_count": dict(pending_count),
        "stores": [
            {"store_id": store.id, "store_name": store.store_name,
             "amounts": {k: str(v) for k, v in per_store[store.id].items()}}
            for store in stores if store.id in per_store
        ],
    }
