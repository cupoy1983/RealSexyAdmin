"""快麦专用通道，按已知系统订单号只读核验，不输出订单原文。"""
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
from dotenv import dotenv_values

from app.config.path_conf import ENV_DIR

Channel = Literal["qimen", "fangzhou"]
QIMEN = "https://33c367ryyg.api.taobao.com/router/qm"
FANGZHOU = "https://ark-api.pinduoduo.com/ark/router"


class ChannelError(ValueError):
    """仅携带可向操作人展示的信息。"""


def required(name: str) -> str:
    value = os.environ.get(name)
    if value is None:
        env_file = ENV_DIR / f".env.{os.getenv('ENVIRONMENT', 'dev')}"
        value = dotenv_values(env_file).get(name)
    value = (value or "").strip()
    if not value:
        raise ChannelError(f"缺少服务端配置 {name}")
    return value


def sorted_params(params: dict) -> str:
    return "".join(key + str(params[key]) for key in sorted(params))


def fangzhou_params(sid: str, timestamp: int) -> dict:
    key = required("KUAIMAI_OPEN_APP_KEY")
    secret = required("KUAIMAI_OPEN_APP_SECRET")
    session = required("KUAIMAI_OPEN_SESSION")
    merchant_sign = hashlib.md5(f"{secret}{key}{timestamp}{secret}".encode()).hexdigest().upper()
    params = {
        "type": "pdd.erp.order.list.get", "version": "V1", "data_type": "JSON",
        "timestamp": str(timestamp), "client_id": required("PDD_ARK_CLIENT_ID"),
        "target_client_id": required("PDD_ARK_KUAIMAI_CLIENT_ID"),
        "access_token": required("PDD_ARK_ACCESS_TOKEN"),
        "sid": f"{key}${session}${merchant_sign}",
        "erp_order_sn_list": json.dumps([sid]), "page": "1", "page_size": "1",
    }
    app_secret = required("PDD_ARK_CLIENT_SECRET")
    params["sign"] = hashlib.md5((app_secret + sorted_params(params) + app_secret).encode()).hexdigest().upper()
    return params


def qimen_params(sid: str, now: datetime) -> dict:
    params = {
        "method": "kuaimai.order.list.query", "v": "2.0", "format": "json",
        "sign_method": "hmac-sha256", "target_app_key": "23204092",
        "app_key": required("QIMEN_APP_KEY"), "customerId": required("QIMEN_CUSTOMER_ID"),
        "warehouseCode": required("QIMEN_WAREHOUSE_CODE"),
        "timestamp": now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "sid": sid, "types": "3", "pageNo": "1", "pageSize": "1",
    }
    params["sign"] = hmac.new(required("QIMEN_APP_SECRET").encode(), sorted_params(params).encode(), "sha256").hexdigest().upper()
    return params


def status(value: object) -> str:
    if value is None or not str(value).strip():
        return "empty"
    return "masked" if re.search(r"[*＊]", str(value)) else "present_unverified"


async def inspect_order(channel: Channel, sid: str) -> dict:
    if not re.fullmatch(r"[0-9]{1,64}", sid):
        raise ChannelError("需要快麦系统订单号")
    now = datetime.now(timezone.utc)
    if channel == "qimen":
        url, params = QIMEN, qimen_params(sid, now)
        row_key, id_key = "trades", "sid"
    elif channel == "fangzhou":
        url, params = FANGZHOU, fangzhou_params(sid, int(now.timestamp()))
        row_key, id_key = "order_list", "erp_order_sn"
    else:
        raise ChannelError("未知订单通道")
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
            response = await client.post(url, data=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        raise ChannelError("专用通道连接或响应失败，请检查授权与网关") from None
    if not isinstance(payload, dict) or "error_response" in payload:
        raise ChannelError("平台拒绝查询，请核对应用权限和商家绑定")
    body = payload
    for wrapper in ("response", "kuaimai_order_list_query_response", "erp_order_list_get_response"):
        if isinstance(payload.get(wrapper), dict):
            body = payload[wrapper]
            break
    rows = body.get(row_key)
    if not isinstance(rows, list):
        raise ChannelError("专用通道返回结构与已知订单契约不一致")
    matches = [r for r in rows if isinstance(r, dict) and str(r.get(id_key)) == sid]
    if len(matches) != 1:
        raise ChannelError("该通道未返回唯一匹配的系统订单")
    row = matches[0]
    if channel == "qimen" and row.get("source") not in {"tb", "tm", "1688"}:
        raise ChannelError("返回订单并非淘系平台订单")
    fields = ("receiverName", "receiverMobile", "receiverAddress") if channel == "qimen" else ("receiver_name", "receiver_mobile", "receiver_address")
    return {label: status(row[key]) if key in row else "field_not_returned"
            for label, key in zip(("name", "mobile", "address"), fields)}
