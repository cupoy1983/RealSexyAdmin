"""整单核对快麦映射，不创建交易。"""
from decimal import Decimal

from app.plugin.module_product.mapping.procurement import CatalogError, number


def failure(code, reason, lines=None):
    return {"ok": False, "code": code, "reason": reason, "lines": lines or []}


def check_recipient(address):
    # 快麦负责解密。只检查必要字段有值，不要求明文或本地解密。
    def present(key):
        return bool(str(address.get(key) or "").strip())

    if not (all(present(key) for key in ("receiverName", "receiverState", "receiverCity",
                                         "receiverDistrict", "receiverAddress"))
            and (present("receiverMobile") or present("receiverPhone"))):
        raise CatalogError("address_missing", "快麦缺少收件字段，请人工核对")


def address_param(address, *, linked=False):
    fields = {"fullName": "receiverName", "mobile": "receiverMobile", "phone": "receiverPhone",
              "provinceText": "receiverState", "cityText": "receiverCity", "areaText": "receiverDistrict",
              "townText": "receiverTown", "postCode": "receiverZip", "address": "receiverAddress"}
    value = {key: str(address.get(source) or "").strip() for key, source in fields.items()}
    required = [value[k] for k in ("fullName", "provinceText", "cityText", "areaText", "address")]
    required.append(value["mobile"] or value["phone"])
    if not all(required) or (not linked and any(mark in field for field in required for mark in ("*", "•", "●"))):
        raise CatalogError("address_missing", "订单收货信息不完整或已脱敏，整单暂停")
    return value


def check_mapping(lines):
    """货源已通过本地档案定位。成本只作为取得交易后的比对基准。"""
    if not lines:
        return failure("mapping_missing", "没有可采购的明细")
    total = Decimal(0)
    for line in lines:
        qty = number(line["quantity"])
        cost = number(line["cost_price"])
        if not qty or qty != qty.to_integral_value():
            return failure("quantity_invalid", "采购数量必须为正整数", lines)
        if cost is None:
            return failure("cost_missing", "规格成本缺失或无效", lines)
        total += cost * qty
    return {"ok": True, "code": "passed", "reason": "本地映射校验通过，待取得交易后核价",
            "cost_total": str(total), "lines": lines, "currency": "CNY"}
