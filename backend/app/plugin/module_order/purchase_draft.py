"""生成自动代发使用的快麦草稿计划。"""

from decimal import Decimal

from app.plugin.module_product.mapping.procurement import CatalogError, number

from .memo import supplier_message


def _source_ids(sale):
    sid = str(sale.get("sid") or "")
    source = str(sale.get("tid") or "")
    if not sid or len(sid) > 64 or not source or len(source) > 128:
        raise CatalogError("draft_identity_missing", "快麦主单号或销售平台单号缺失，须人工核对")
    sales_tids = {str(line.get("tid") or "") for line in sale.get("orders") or []} - {""}
    if sales_tids - {source}:
        raise CatalogError("draft_merged_order", "快麦合并单含多个销售平台单号，草稿关联方式待核实")
    return sid, source


def _group_items(checked_lines):
    items = {}
    for line in checked_lines:
        sku = str(line.get("sku_code") or "")
        price, quantity = number(line.get("cost_price")), number(line.get("quantity"))
        if (not sku or len(sku) > 64 or price is None or quantity is None
                or quantity <= 0 or quantity != quantity.to_integral_value()):
            raise CatalogError("draft_goods_invalid", "采购草稿缺少稳定规格编码、有效金额或整数数量")
        target = (line["offer_id"], line["spec_id"], line.get("source_sku_id"))
        if sku in items and (items[sku]["target"] != target or items[sku]["price"] != price):
            raise CatalogError("draft_goods_ambiguous", "同一个快麦规格出现多个货源或单价，须人工核对")
        item = items.setdefault(sku, {"quantity": 0, "price": price, "target": target})
        item["quantity"] += int(quantity)
    if not items:
        raise CatalogError("draft_goods_invalid", "采购草稿缺少商品明细")
    return items


def build_draft_plan(sale, checked_lines, *, standard_message=None):
    sid, source = _source_ids(sale)
    items = _group_items(checked_lines)
    plan = {
        "outer_code": sid, "source_order_id": source, "status": "WAIT_VERIFY",
        "sku_count": len(items), "quantity": sum(item["quantity"] for item in items.values()),
        "cost_total": str(sum((item["quantity"] * item["price"] for item in items.values()), Decimal(0))),
    }
    message = supplier_message(sale, standard_message)
    if message:
        plan["supplier_message"] = message
    return plan
