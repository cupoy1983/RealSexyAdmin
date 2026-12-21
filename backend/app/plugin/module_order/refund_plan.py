"""只退能逐行核对的整条采购子单。金额转换仅在平台边界进行。"""

import json
from collections import defaultdict
from decimal import Decimal

from app.core.exceptions import CustomException
from app.plugin.infra.integration import ali1688_orders
from app.plugin.module_ecommerce.fic_order.purchase_sync import payment_breakdown


def check(condition, reason):
    if not condition:
        raise CustomException(msg=reason)


def requested(row):
    actual = row.platform_refund_amount
    if actual is not None and actual > 0:
        return actual
    return row.requested_amount


def refund_scope(sale, lines, ticket, details, snapshot, trade):
    amounts = payment_breakdown(trade)
    check(amounts and ticket.aftersale_type in {"1", "5"} and ticket.goods_status in (None, "1"),
          "实付未核准、已收货或涉及退货，请人工核对")
    state = trade["baseInfo"]["status"]
    check(state in {"waitsellersend", "waitbuyerreceive"}, "交易状态不支持自动仅退款")
    shipped = state == "waitbuyerreceive"
    check(not shipped or ticket.goods_status == "1", "已发货，需确认未收货并拦截")
    return match_lines(sale, lines, ticket, details, snapshot, trade["productItems"], state, amounts, shipped)


def match_lines(sale, lines, ticket, details, snapshot, products, state, amounts, shipped):
    selected = {d.order_detail_id: d for d in details}
    check(lines and selected and len(selected) == len(details) and set(selected) <= {line.id for line in lines},
          "销售售后明细无法唯一对应")
    full = len(selected) == len(lines)
    target = sale.paid_amount if full else sum(line.paid_amount or 0 for line in lines if line.id in selected)
    check(target and target > 0 and requested(ticket) == target, "仅退部分金额或金额未核准，请人工处理")
    source = snapshot.get("trade_lines", snapshot.get("validation", {}).get("lines", []))
    by_id = {str(x["line_id"]): x for x in source}
    check(len(source) == len(by_id) == len(lines), "缺少采购时的销售子单映射")
    groups = defaultdict(int)
    wanted = set()
    for line in lines:
        item = by_id.get(line.source_detail_id)
        check(item and Decimal(item["quantity"]) == line.quantity and line.quantity > 0, "销售子单数量发生变化")
        check(item.get("offer_id") and item.get("spec_id"), "采购规格映射不完整")
        key = str(item["offer_id"]), str(item["spec_id"])
        groups[key] += line.quantity
        if line.id in selected:
            detail = selected[line.id]
            check(detail.requested_quantity == line.quantity and
                  (full or (line.paid_amount and requested(detail) == line.paid_amount)),
                  "无法精确退指定数量或金额，请人工处理")
            wanted.add(key)
    for line in lines:
        item = by_id[line.source_detail_id]
        check(line.id in selected or (str(item["offer_id"]), str(item["spec_id"])) not in wanted,
              "同规格只退部分数量，不能扩大退款范围")
    entries, payment = [], Decimal(0)
    for product in products:
        key = str(product.get("productID")), str(product.get("specId"))
        check(key in groups and Decimal(str(product.get("quantity"))) == groups.pop(key)
              and product.get("quantityFactor") in (None, 1, "1") and not product.get("closeReason"),
              "采购子单规格或数量无法确认")
        if key in wanted:
            entry = product.get("subItemIDString") or product.get("subItemID")
            check(type(entry) in (int, str) and str(entry).isdigit() and int(entry) > 0
                  and product.get("status", state) == state, "采购子单编号或状态异常")
            entries.append(int(entry))
            payment += Decimal(str(product["itemAmount"]))
    check(not groups and len(set(entries)) == len(entries) == len(wanted) and 0 < payment <= amounts[0],
          "采购商品实付或子单范围不一致")
    return {"entries": sorted(entries), "payment": int(payment * 100),
            "shipping": int(amounts[1] * 100) if full else 0, "full": full, "shipped": shipped}


async def refund_body(buyer, scope):
    status = "refundWaitBuyerReceive" if scope["shipped"] else "refundWaitSellerSend"
    reasons = await ali1688_orders.refund_reasons(buyer, scope["entries"], status)
    reason = next((r for r in reasons if r.get("name") in {"不想要了", "不想买了", "买家不想要了", "其他", "其它"}
                   and r.get("needVoucher") is False and type(r.get("noRefundCarriage")) is bool
                   and str(r.get("id", "")).isdigit() and int(r["id"]) > 0), None)
    check(reason, "未找到适用的免凭证退款原因，请人工申请")
    return {"orderId": buyer, "orderEntryIds": json.dumps(scope["entries"]), "disputeRequest": "refund",
            "applyPayment": str(scope["payment"]), "applyCarriage": "0" if reason["noRefundCarriage"] else str(scope["shipping"]),
            "applyReasonId": str(reason["id"]), "description": "下游订单申请退款，请协助取消采购",
            "goodsStatus": status}
