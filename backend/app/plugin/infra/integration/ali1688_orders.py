"""1688 买家订单查询、未付款取消和退款申请。"""
import asyncio
import hashlib
import hmac
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC

from app.core.exceptions import CustomException

from .ali1688_config import ali1688_settings

DETAIL = "alibaba.trade.get.buyerView"
LIST = "alibaba.trade.getBuyerOrderList"
REFUND_DETAIL = "alibaba.trade.refund.OpQueryOrderRefund"
REFUND_LIST = "alibaba.trade.refund.OpQueryBatchRefundByOrderIdAndStatus"
REASONS = "alibaba.trade.getRefundReasonList"
CREATE_REFUND = "alibaba.trade.createRefund"
CANCEL_UNPAID = "alibaba.trade.cancel"


def _read(api, body):
    assert api in {DETAIL, LIST, REFUND_DETAIL, REFUND_LIST, REASONS}
    return _request(api, body)


def _request(api, body):
    config = ali1688_settings()
    key, secret, token = (getattr(config, name).get_secret_value() for name in ("ALI1688_APP_KEY", "ALI1688_APP_SECRET", "ALI1688_ACCESS_TOKEN"))
    if not all((key, secret, token)):
        raise CustomException(msg="1688 回查凭据未配置完整")
    path = f"param2/1/com.alibaba.trade/{api}/{key}"
    params = {"access_token": token, **body}
    params["_aop_signature"] = hmac.new(secret.encode(), (path + "".join(k + params[k] for k in sorted(params))).encode(), hashlib.sha1).hexdigest().upper()
    request = urllib.request.Request("https://gw.open.1688.com/openapi/" + path, data=urllib.parse.urlencode(params).encode(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise CustomException(msg="1688 订单回查失败，请检查单号或稍后重试") from None
    if not isinstance(result, dict):
        raise CustomException(msg="1688 订单回查响应无效")
    return result


async def detail(order_id):
    if not str(order_id).isdigit() or len(str(order_id)) > 64:
        raise CustomException(msg="1688 单号格式无效")
    return await asyncio.to_thread(_read, DETAIL, {"webSite": "1688", "orderId": str(order_id)})


async def refund_detail(refund_id: str):
    if not re.fullmatch(r"[A-Z]{0,4}[0-9]{1,64}", refund_id):
        raise CustomException(msg="1688 退款单号格式无效")
    return await asyncio.to_thread(_read, REFUND_DETAIL, {"refundId": refund_id})


async def active_or_completed_refunds(order_id: str, *, completed: bool):
    if not re.fullmatch(r"[0-9]{1,64}", order_id):
        raise CustomException(msg="1688 单号格式无效")
    return await asyncio.to_thread(_read, REFUND_LIST, {"orderId": order_id, "queryType": "3" if completed else "1"})


async def refund_reasons(order_id, entries, goods_status):
    data = await asyncio.to_thread(_read, REASONS, {
        "orderId": order_id, "orderEntryIds": json.dumps(entries), "goodsStatus": goods_status,
    })
    envelope = data.get("result") or {}
    if envelope.get("success") not in (True, "true"):
        raise CustomException(msg="无法确认可用退款原因")
    return (envelope.get("result") or {}).get("reasons") or []


async def create_refund(body):
    data = await asyncio.to_thread(_request, CREATE_REFUND, body)
    envelope = data.get("result") or {}
    refund_no = str((envelope.get("result") or {}).get("refundId") or "")
    if envelope.get("success") not in (True, "true") or not re.fullmatch(r"[A-Z]{0,4}[0-9]{1,64}", refund_no):
        raise CustomException(msg="退款结果未确认，禁止重复申请")
    return refund_no


async def cancel_unpaid(order_id: str):
    if not re.fullmatch(r"[0-9]{1,64}", order_id):
        raise CustomException(msg="1688 单号格式无效")
    result = await asyncio.to_thread(_request, CANCEL_UNPAID, {
        "webSite": "1688", "tradeID": order_id, "cancelReason": "buyerCancel",
    })
    if result.get("success") not in (True, "true"):
        raise CustomException(msg="1688 未接受取消请求，请核对交易状态")


async def orders(start, end, page, *, external_order_id=None):
    def formatted(value):
        utc = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return utc.strftime("%Y%m%d%H%M%S000%z")

    if start > end or not 1 <= page <= 500:
        raise CustomException(msg="1688 查询时间范围或页码无效")
    body = {"createStartTime": formatted(start), "createEndTime": formatted(end),
            "page": str(page), "pageSize": "20", "needBuyerAddressAndPhone": "true"}
    if external_order_id is not None:
        body.update(outOrderId=external_order_id, pageSize="2", needBuyerAddressAndPhone="false")
    return await asyncio.to_thread(_read, LIST, body)


async def order_by_external_id(start, end, external_order_id: str) -> str | None:
    if not external_order_id or len(external_order_id) > 128:
        raise CustomException(msg="1688 外部采购编号无效")
    response = await orders(start, end, 1, external_order_id=external_order_id)
    total, rows = str(response.get("totalRecord")), response.get("result")
    if response.get("success") in (False, "false") or response.get("errorCode"):
        raise CustomException(msg="1688 外部采购编号查询未成功")
    if total == "0" and rows in (None, []):
        return None
    if not isinstance(rows, list) or len(rows) != 1 or total != "1" or not isinstance(rows[0], dict):
        raise CustomException(msg="1688 外部采购编号未返回唯一交易，需人工核对")
    base = rows[0].get("baseInfo")
    if not isinstance(base, dict):
        raise CustomException(msg="1688 未返回采购交易编号")
    order_id = str(base.get("idOfStr") or base.get("id") or "")
    if (not order_id.isascii() or not order_id.isdigit()
            or base.get("outOrderId") not in (None, "", external_order_id)):
        raise CustomException(msg="1688 返回的采购交易或外部编号无法确认")
    return order_id
