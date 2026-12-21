"""核对快麦采购归属。采购内部单号、外部编号和销售平台单号各自保留。"""

from collections import Counter
from dataclasses import dataclass

from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

from .sync import _identifier, _money


class PurchaseLookupError(CustomException):
    """可以直接展示的采购回查异常。"""


class MultiplePurchases(PurchaseLookupError):
    """等待人工关闭多余的采购单后自动复查。"""


def _single(result, field, expected, *, allow_empty=False):
    rows, total = result.get("list"), result.get("total")
    if result.get("success") is not True:
        raise PurchaseLookupError(msg="快麦未确认采购查询结果")
    if allow_empty and str(total) == "0" and rows in (None, []):
        return None
    if (isinstance(rows, list) and len(rows) > 1) or (str(total).isdigit() and int(total) > 1):
        raise MultiplePurchases(msg="同一编号查到多张快麦采购单，请关闭多余采购单，系统会自动复查")
    if (not isinstance(rows, list) or len(rows) != 1 or (total is not None and str(total) != "1")
            or not isinstance(rows[0], dict) or _identifier(rows[0].get(field)) != expected):
        raise PurchaseLookupError(msg="快麦采购查询没有返回唯一的精确结果")
    return rows[0]


def _active_external(result, sid, platform_order, has_link):
    rows, total = result.get("list"), str(result.get("total"))
    if not isinstance(rows, list) or len(rows) < 2:
        return _single(result, "sourceId", sid, allow_empty=True), 0
    if (result.get("success") is not True or total != str(len(rows)) or not platform_order or not has_link
            or any(not isinstance(row, dict) or _identifier(row.get("sourceId")) != sid
                   or _identifier(row.get("sourceOrderId")) != platform_order for row in rows)):
        raise PurchaseLookupError(msg="同一编号查到多张快麦采购单，须人工核对")
    keys = {_identifier(row.get("sourceKey")) for row in rows} - {None}
    active = [row for row in rows if row.get("status") in (
        "WAIT_VERIFY", "VERIFYING", "GOODS_NOT_ARRIVED", "GOODS_PART_ARRIVED", "FINISHED",
    )]
    closed_count = sum(row.get("status") == "GOODS_CLOSED" for row in rows)
    if len(keys) > 1 or len(active) != 1 or closed_count != len(rows) - 1:
        raise MultiplePurchases(msg="同一编号有多张有效或状态未知的采购单，请核对并关闭多余采购单，系统会自动复查")
    return active[0], closed_count


async def read_linked_purchase(client: KuaimaiClient, code: str):
    header = _single(await client.purchase_by_code(code), "code", code)
    purchase_id = _identifier(header.get("id"))
    if not purchase_id:
        raise PurchaseLookupError(msg="快麦采购单缺少系统 ID")
    return header, await read_purchase_details(client, purchase_id), purchase_id


async def read_purchase_details(client: KuaimaiClient, purchase_id: str):
    response = await client.purchase_details(purchase_id)
    details = response.get("list")
    if (response.get("success") is not True or not isinstance(details, list) or not details
            or any(not isinstance(line, dict) or _identifier(line.get("purchaseOrderId")) != purchase_id for line in details)):
        raise PurchaseLookupError(msg="快麦采购明细归属不一致")
    return details


def _items(lines, *, sales):
    item_key, sku_key, quantity_key = (
        ("itemSysId", "skuSysId", "num") if sales else ("sysItemId", "sysSkuId", "count")
    )
    items = Counter()
    for line in lines:
        item = _identifier(line.get(item_key))
        sku = _identifier(line.get(sku_key))
        quantity = _money(line.get(quantity_key))
        if not item or not sku or "0" in (item, sku) or quantity is None or quantity <= 0:
            return None
        items[item, sku] += quantity
    return items or None


@dataclass(frozen=True)
class PurchaseReference:
    code: str
    status: str
    evidence: str
    same_items: bool = False
    closed_history: int = 0
    purchase_id: str | None = None
    supplier_code: str | None = None
    source_sid: str | None = None

    @property
    def reason(self):
        if self.evidence == "external_code":
            return "系统主单号命中外部采购编号，须核对销售明细关联后才可复用"
        if self.status == "GOODS_CLOSED":
            return "快麦原采购单已关闭，须核对 1688 交易状态和同号重购规则"
        if self.same_items:
            if self.closed_history:
                return "销售子单指向唯一有效采购单，另有已关闭历史单，须核对两侧 1688 交易"
            return "快麦已有采购单，销售明细、规格及数量回查一致，须先核对其 1688 交易"
        return "快麦已有采购单，销售明细、规格或数量待人工核对"


async def check_existing_purchase(sale):
    """未命中仅表示本次查询无记录。命中时不凭外部编号直接复用。"""
    sid = _identifier(sale.get("sid"))
    if not sid:
        raise PurchaseLookupError(msg="快麦回查缺少销售主单号")
    lines = sale.get("orders") or []
    linked = {_identifier(line.get("caigouCode")) for line in [*lines, *(sale.get("closeOrders") or [])]} - {None}
    if len(linked) > 1:
        raise MultiplePurchases(msg="同一销售主单关联多张采购单，请关闭多余采购单，系统会自动复查")
    client = KuaimaiClient(None)
    platform_order = _identifier(sale.get("tid"))
    external, closed_history = _active_external(
        await client.purchase_by_external_code(sid), sid, platform_order, bool(linked),
    )
    if not linked:
        if external is None:
            return None
        code = _identifier(external.get("code"))
        if not code:
            raise PurchaseLookupError(msg="外部编号命中但缺少快麦采购单号")
        return PurchaseReference(code, str(external.get("status") or ""), "external_code")

    code = next(iter(linked))
    header, details, purchase_id = await read_linked_purchase(client, code)
    if external is not None and _identifier(external.get("id")) != purchase_id:
        raise PurchaseLookupError(msg="销售子单与外部采购编号指向不同采购单，须人工核对")
    sale_items = _items(lines, sales=True)
    same_items = (
        bool(platform_order) and _identifier(header.get("sourceOrderId")) == platform_order
        and bool(sale_items) and sale_items == _items(details, sales=False)
        and all(_identifier(line.get("caigouCode")) == code for line in lines)
    )
    return PurchaseReference(code, str(header.get("status") or ""), "sale_detail", same_items, closed_history,
                             purchase_id, _identifier(header.get("supplierCode")), _identifier(header.get("sourceId")))
