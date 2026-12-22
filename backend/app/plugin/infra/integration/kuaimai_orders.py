"""快麦销售订单查询、匹配与单笔普通审单。契约来自 CLI registry trade.search 的实时 schema。"""
from datetime import UTC, datetime

from app.core.exceptions import CustomException

from .kuaimai_cli import _run

SEARCH = "trade.search.Y1650-175151"
DETAIL = "trade.search.sids.Y1650-174827"
SHOP_SKUS = "item.shopItem.platform.queryList.Y1220-174599"
MATCH_SKU = "item.intelligent.singleMatch.Y1220-111109"


async def unique_shop_sku(item_id: str, sku_id: str, shop_id: str, platform: str, product_code: str, sku_code: str) -> dict:
    import json

    if not (item_id.isdigit() and sku_id.isdigit() and shop_id.isdigit() and platform and product_code and sku_code):
        raise CustomException(msg="销售平台商品、规格、店铺或编码缺失")
    # 匹配接口只有商品及规格 ID。先跨店精确查找，避免把同 ID 的其他店铺一并绑定。
    body = dict.fromkeys((
        "deliveryModels", "deliveryTimeLimit", "itemTagIds", "listTimeEnd", "listTimeStart", "orderSortStr",
        "priceImportMax", "priceImportMin", "priceMax", "priceMin", "putawayNumSet",
        "scheduledOffSale", "scheduledOnSale", "syncStock", "sysItemId", "sysSkuId",
    ), "")
    body.update({
        "type": "1", "numIids": item_id, "skuIds": sku_id, "isAccurate": "1", "isAccurateOuterId": "1",
        "isAccurateSkuOuterId": "1", "tagQueryType": "0",
        "pageNo": "1", "pageSize": "2", "page.pageNo": "1", "page.pageSize": "2",
    })
    response = await _run(["web", "call", SHOP_SKUS, "--body", json.dumps(body)])
    rows = response.get("data")
    if (response.get("result") != 1 or response.get("suc") is False or not isinstance(rows, list)
            or len(rows) != 1 or not isinstance(rows[0], dict)):
        raise CustomException(msg="快麦店铺规格缺失或跨店不唯一，请人工匹配")
    row = rows[0]
    if (str(row.get("numIid") or "") != item_id or str(row.get("skuId") or "") != sku_id
            or str(row.get("userId") or "") != shop_id or row.get("source") != platform
            or row.get("outerId") != product_code or row.get("skuOuterId") != sku_code):
        raise CustomException(msg="快麦店铺商品身份或规格编码不一致，请人工匹配")
    return row


async def request_sku_match(item_id: str, sku_id: str) -> None:
    import json

    if not item_id.isdigit() or not sku_id.isdigit():
        raise CustomException(msg="销售平台商品或规格 ID 无效")
    response = await _run(["web", "call", MATCH_SKU, "--body", json.dumps({"numIid": item_id, "skuId": sku_id})], writing=True)
    if response.get("result") != 1 or response.get("suc") is False:
        raise CustomException(msg="快麦未确认提交智能匹配，请人工核对")


async def detail(sid: str) -> dict:
    import json

    result = await _run(["web", "call", DETAIL, "--body", json.dumps({"sids": sid})])
    data = result.get("data") if isinstance(result, dict) else None
    rows = data.get("list") if isinstance(data, dict) else None
    if result.get("result") != 1 or not isinstance(rows, list):
        raise CustomException(msg="快麦订单详情响应无效")
    matches = [row for row in rows if str(row.get("sid")) == sid]
    if len(matches) != 1:
        raise CustomException(msg="快麦最新主单不存在或不唯一，请先核对合单结果")
    return matches[0]


async def search(start: datetime, end: datetime, page: int, *, initial: bool, cancelled: bool) -> dict:
    import json

    def millis(value):
        return int(value.replace(tzinfo=UTC).timestamp() * 1000)

    body = {"queryId": 8, "timeType": "pay_time" if initial else "upd_time",
            "startTime": millis(start), "endTime": millis(end), "pageNo": page,
            "pageSize": 500, "needOrder": 1, "useHasNext": 1,
            "isCancel": int(cancelled), "field": "upd_time", "order": "asc"}
    result = await _run(["web", "call", SEARCH, "--body", json.dumps(body)])
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("result") != 1 or not isinstance(data, dict):
        raise CustomException(msg="快麦订单查询失败或响应不完整，本轮未更新")
    # 快麦确认总数为零时会省略 list，例如所选时间内没有作废单。
    if data.get("list") is None and data.get("total") == 0 and data.get("hasNext") is False:
        return {**data, "list": []}
    if not isinstance(data.get("list"), list):
        raise CustomException(msg="快麦订单列表缺失，本轮未更新")
    # 缺少翻页标识不能静默当末页，否则会推进错误游标。
    if not isinstance(data.get("hasNext"), bool):
        raise CustomException(msg="快麦订单分页标识缺失，本轮未更新")
    return data


async def audit_one(sid: str) -> bool | None:
    """仅按单个系统单号普通审核。最终结果必须回读原单。"""
    import json

    if not sid.isascii() or not sid.isdigit() or not 0 < int(sid) < 2**63:
        raise CustomException(msg="无效的快麦系统单号")
    body = {"userSearch": "0", "sids": sid, "sid": sid, "containInsufficient": "false"}
    result = await _run(["web", "call", "trade.audit.Y1650-84818", "--body", json.dumps(body)], writing=True)
    data = result.get("data") or {}
    if any(str(r.get("sid")) == sid for r in data.get("errorResult") or []):
        return False
    if result.get("result") == 1 and (data.get("status") == "success" or any(
        str(r.get("sid")) == sid and r.get("success") is True for r in data.get("successResult") or []
    )):
        return True
    return None


def positive_id(value):
    value = str(value)
    if not value.isascii() or not value.isdigit() or not 0 < int(value) < 2**63:
        raise CustomException(msg="快麦单号、仓库或模板编号无效")
    return value


async def templates(warehouse):
    import json

    result = await _run(["web", "call", "trade.warehouse.template.simple.list.Y1650-169635",
                         "--params", json.dumps({"warehouseId": positive_id(warehouse)})])
    if result.get("result") != 1 or not isinstance(result.get("data"), list):
        raise CustomException(msg="无法读取仓库面单模板")
    return [t for t in result["data"] if t.get("liveStatus") == 1 and t.get("isWlb") == 1
            and t.get("isManulfill") == 0 and t.get("templateName")]


async def assign_template(sid, warehouse, template):
    import json

    body = {"sid": positive_id(sid), "warehouseId": positive_id(warehouse), "bizType": "0",
            "templateId": positive_id(template), "templateType": "0", "needGetWaybill": "0", "cancelOutsid": "1"}
    await _run(["web", "call", "trade.logistics.wlb.batch.update.Y1650-175219",
                "--body", json.dumps(body)], writing=True)
