"""从卖家备注中读取明确标注给代发供应商的内容。"""

import re


def message_text(value):
    if not isinstance(value, str):
        return None
    return value.strip() or None


def dropship_memo(value):
    if not isinstance(value, str):
        return None
    entries = (piece.strip() for piece in re.findall(r"【代发】([^【\r\n]*)", value))
    return "\n".join(part for part in entries if part) or None


def supplier_message(sale, standard):
    return "\n".join(part for part in (
        message_text(sale.get("buyerMessage")), dropship_memo(sale.get("sellerMemo")), message_text(standard),
    ) if part) or None
