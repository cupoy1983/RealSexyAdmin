import json
from decimal import Decimal

from ..common.numbers import round_cent

def table_rows(fields: dict, label: str) -> list[dict]:
    value = fields.get(label)
    if value in (None, "", "[]"):
        return []
    payload = json.loads(value) if isinstance(value, str) else value
    if not isinstance(payload, list):
        raise ValueError("审批明细格式无效")
    return [
        {cell["label"]: cell.get("value") for cell in row["rowValue"]}
        for row in payload
        if isinstance(row, dict) and "rowValue" in row
    ]


def money(value: object) -> Decimal:
    if isinstance(value, dict):
        value = value.get("amount") or value.get("value")
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("审批金额无效")
    return round_cent(amount)


def purchase_freight_amounts(fields: dict) -> list[Decimal]:
    """取商品采购详单上填写的非零运费。"""
    if fields.get("采购类型") != "商品采购":
        return []
    amounts = []
    for row in table_rows(fields, "采购详单"):
        value = row.get("运费")
        if value is None or str(value).strip().lower() in {"", "null"}:
            continue
        amount = money(value)
        if amount != 0:
            amounts.append(amount)
    return amounts
