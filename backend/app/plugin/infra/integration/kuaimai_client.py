"""快麦 ERP 开放平台 V2 客户端（商品域）。

官方协议（https://open.kuaimai.com/docs/api/API文档/商品/）：
- 统一入口 https://gw.superboss.cc/router，`method` 是公共参数而不是 URL 路径；
- POST + application/x-www-form-urlencoded，sign_method=hmac，签名 HMAC_MD5；
- session 是快麦下发的 access_token，不走换取令牌接口，因此不需要 Redis 通行证缓存。

第三方对接统一归 `app/plugin/infra/integration/`（ADR-0035），商品中心调用本客户端，
不另建子模块。发请求复用本包 `http.py::request_json()`，`http.py` 零改动；本文件只保留
快麦自己的地址、公共参数、签名、判错与商品接口的参数约束。

旧调用方 `KuaimaiApiOrderDataSource` 只实例化 `KuaimaiClient(redis)`，构造签名保留；
`list_shops()`、Bearer 换 token、`cached_access_token` 不在商品域范围内，已删除（ADR-0046）。
"""

import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from redis.asyncio.client import Redis

from app.config.setting import settings
from app.core.exceptions import CustomException
from app.core.logger import logger

from .http import request_json

_ROUTER = "https://gw.superboss.cc/router"
_GMT8 = timezone(timedelta(hours=8))
_VERSION = "1.0"
_SIGN_METHOD = "hmac"  # 官方可选 hmac / md5 / hmac-sha256；只读探针实测 hmac 通过
_MAX_PAGE_SIZE = 200
_MAX_BATCH_CODES = 20

# 连接层重试（ADR-0046 决策 6）：本机沙箱代理 127.0.0.1:49767 会间歇性 ConnectError，
# 此时 TCP 未建立、请求根本没发出，只读接口重试无副作用。最多 2 次、指数退避。
# 「请求已发出的超时」不在此列——那要走先判存再决定的原口径。
_CONNECT_RETRIES = 2
_CONNECT_RETRY_BASE = 0.3
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


def is_item_not_found(error: CustomException) -> bool:
    """Match the explicit no-item response from the single-item endpoint."""
    return error.msg.startswith("快麦查询单个商品明细失败: [20110]")


def _require_credentials() -> tuple[str, str, str]:
    """校验参与请求的三个凭据键；只报缺哪个键，绝不回显值。"""
    missing = [
        name
        for name in ("KUAIMAI_APP_KEY", "KUAIMAI_APP_SECRET", "KUAIMAI_ACCESS_TOKEN")
        if not getattr(settings, name, "")
    ]
    if missing:
        raise CustomException(msg=f"快麦 ERP 未配置，缺少：{', '.join(missing)}")
    return settings.KUAIMAI_APP_KEY, settings.KUAIMAI_APP_SECRET, settings.KUAIMAI_ACCESS_TOKEN


def _build_sign(params: dict[str, Any], secret: str) -> str:
    """官方 Python 示例：去掉 sign 与 null → 参数名 ASCII 排序 → 名值拼接 → HMAC_MD5 十六进制。"""
    filtered = {k: v for k, v in params.items() if k != "sign" and v is not None}
    source = "".join(f"{k}{v}" for k, v in sorted(filtered.items()))
    return hmac.new(secret.encode("utf-8"), source.encode("utf-8"), hashlib.md5).hexdigest()


def _normalize_biz(biz: dict[str, Any] | None) -> dict[str, Any]:
    """把复杂字段转成快麦 form 协议的字符串，保证「签名用的值」＝「实际发送的值」。

    官方点名 `skus` 必须先转成 JSON 字符串；`extendPics`、`customAttribute` 等同理。
    bool 转小写 true/false（form 里 Python 的 True/False 快麦不认）。
    """
    out: dict[str, Any] = {}
    for key, value in (biz or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple, dict)):
            out[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            out[key] = value
    return out


def _common_params(method: str, biz: dict[str, Any] | None = None) -> dict[str, Any]:
    """组装公共参数 + 业务参数并签名；session 直接取配置，不换取、不缓存。"""
    app_key, app_secret, session = _require_credentials()
    params: dict[str, Any] = {
        "method": method,
        "appKey": app_key,
        "timestamp": datetime.now(_GMT8).strftime("%Y-%m-%d %H:%M:%S"),
        "version": _VERSION,
        "sign_method": _SIGN_METHOD,
        "session": session,
        "format": "json",
    }
    params.update(_normalize_biz(biz))
    params["sign"] = _build_sign(params, app_secret)
    return params


class KuaimaiClient:
    """快麦 ERP V2 商品客户端：连通性、商品分类树、类目字典、商品查询、编码核对、新增／修改商品。

    `redis` 仅为兼容旧调用方的构造签名保留，本期不使用（ADR-0046）。
    """

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def _call(
        self,
        method: str,
        biz: dict[str, Any] | None = None,
        *,
        action: str,
        retry_connect: bool = False,
    ) -> dict[str, Any]:
        """发一次带签名的 form 请求并按 success 判错；诊断信息只带 code/msg/trace_id。

        `retry_connect` 仅供只读接口开启：连接未建立时最多重试 2 次（指数退避），
        请求已发出的超时与写回接口一律不重试（ADR-0046 决策 6）。
        """
        for attempt in range(_CONNECT_RETRIES + 1):
            try:
                data = await request_json("POST", _ROUTER, "快麦", data=_common_params(method, biz))
                break
            except _CONNECT_ERRORS as exc:
                if not retry_connect or attempt >= _CONNECT_RETRIES:
                    raise
                logger.warning(
                    f"快麦{action}连接失败（第 {attempt + 1} 次，{type(exc).__name__}），"
                    f"{_CONNECT_RETRY_BASE * (2**attempt):.1f}s 后重试"
                )
                await asyncio.sleep(_CONNECT_RETRY_BASE * (2**attempt))
        if data.get("success") is False:
            trace = data.get("trace_id") or data.get("traceId") or "-"
            raise CustomException(
                msg=f"快麦{action}失败: [{data.get('code')}] {data.get('msg') or '未知错误'}（trace_id={trace}）"
            )
        return data

    async def ping(self) -> dict[str, Any]:
        """连通性／签名自检：open.system.time.get，无业务参数、无副作用。"""
        return await self._call("open.system.time.get", action="连通性检查", retry_connect=True)

    async def list_aftersales(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._call("erp.aftersale.list.query", params, action="查询售后工单", retry_connect=True)

    async def resolve_aftersale(self, workorder_id: str) -> bool:
        result = await self._call("erp.aftersale.workorder.resolve", {"workOrderIds": workorder_id},
                                  action="解决售后工单")
        return result.get("success") is True and not result.get("errors")

    async def purchase_by_code(self, code: str) -> dict[str, Any]:
        return await self._call("purchase.order.query", {"code": code, "pageNo": 1, "pageSize": 20},
                                action="按单号查采购单", retry_connect=True)

    async def purchase_by_external_code(self, code: str) -> dict[str, Any]:
        return await self._call("purchase.order.query", {"outerCode": code, "pageNo": 1, "pageSize": 20},
                                action="按外部编号查采购单", retry_connect=True)

    async def purchase_details(self, purchase_id: str) -> dict[str, Any]:
        return await self._call("purchase.order.get", {"id": purchase_id},
                                action="查采购单明细", retry_connect=True)

    async def purchase_suppliers(self, page: int) -> dict[str, Any]:
        return await self._call("supplier.list.query", {"pageNo": page, "pageSize": 200, "status": "1"},
                                action="查询合作中的采购供应商", retry_connect=True)

    async def get_classifies(self) -> list[dict[str, Any]]:
        """拉取快麦类目字典（辅助），返回 classifies[]（id / name / parentId / created / modified）。

        本账套实测仅「成人」一条；官方类目接口没有编码字段，只有 id。
        本域主数据是 seller cat 商品分类树，见 get_seller_cats()；二者不可混用（ADR-0046）。
        """
        data = await self._call("item.classify.list.get", action="拉取快麦类目字典", retry_connect=True)
        rows = data.get("classifies") or []
        if not isinstance(rows, list):
            raise CustomException(msg="快麦类目字典返回格式异常")
        return rows

    async def get_seller_cats(self) -> list[dict[str, Any]]:
        """拉取商品分类树（本域类目主数据），返回 sellerCats[] 扁平数组。

        字段 id / cid / parentCid / name / created / modified：parentCid=0 为一级，
        cid=-1 为未分类。实测一次返回 100 条，疑似服务端上限，可能有节点的父级不在返回集；
        补链由业务层用商品 sellerCats[].fullName 做，客户端不推断（ADR-0046、设计文档第二节）。
        官方无按父级／分页查询的参数，故本方法不接收入参。
        """
        data = await self._call("erp.item.seller.cat.list.get", action="拉取商品分类树", retry_connect=True)
        rows = data.get("sellerCats") or []
        if not isinstance(rows, list):
            raise CustomException(msg="快麦商品分类树返回格式异常")
        return rows

    async def list_items(
        self,
        page_no: int = 1,
        page_size: int = 40,
        *,
        active_status: int | None = None,
        start_modified: str | None = None,
        end_modified: str | None = None,
    ) -> dict[str, Any]:
        """分页拉商品（item.list.query），返回完整响应（含 items[] 与 total）。

        pageSize 上限 200；官方不支持按类目或商家编码前缀过滤，也不接受自定义
        orderBy（传 created:desc 实测返回 code=20004），故不提供这两类参数。
        """
        if page_no < 1 or not 1 <= page_size <= _MAX_PAGE_SIZE:
            raise CustomException(msg=f"快麦商品分页参数不合法：pageNo>=1，pageSize 1~{_MAX_PAGE_SIZE}")
        return await self._call(
            "item.list.query",
            {
                "pageNo": page_no,
                "pageSize": page_size,
                "activeStatus": active_status,
                "startModified": start_modified,
                "endModified": end_modified,
            },
            action="拉取商品列表",
            retry_connect=True,
        )

    async def get_item(
        self,
        *,
        outer_id: str | None = None,
        sys_item_id: int | None = None,
        whether_return_purchase: int | None = None,
    ) -> dict[str, Any] | None:
        """单品明细（item.single.get）：outerId 与 sysItemId 二选一，返回 item 字典。

        用于发布前按主商家编码判存。查不到时快麦可能返回错误码而非空 item，
        是否算「不存在」由业务层按 code 决定，本客户端不替业务层下结论。
        """
        if bool(outer_id) == bool(sys_item_id):
            raise CustomException(msg="快麦单品查询：outerId 与 sysItemId 必须且只能传一个")
        data = await self._call(
            "item.single.get",
            {
                "outerId": outer_id,
                "sysItemId": sys_item_id,
                "whetherReturnPurchase": whether_return_purchase,
            },
            action="查询单个商品明细",
            retry_connect=True,
        )
        item = data.get("item")
        return item if isinstance(item, dict) else None

    async def list_items_batch(
        self,
        *,
        outer_ids: list[str] | None = None,
        sys_item_ids: list[int] | None = None,
        return_skus: int = 1,
    ) -> list[dict[str, Any]]:
        """按编码精确批量核对（erp.item.list.get），一次最多 20 个，返回 items[]。

        outerIds 与 sysItemIds 二选一。这是发码后的「编码是否已占用」核对，不是批量导入
        或批量发布（ADR-0046 本期不做批量）；官方没有按前缀查最大序号的接口，
        自增序号仍须本地维护序列表。
        """
        chosen = outer_ids if outer_ids else sys_item_ids
        if bool(outer_ids) == bool(sys_item_ids) or not chosen:
            raise CustomException(msg="快麦批量查询：outerIds 与 sysItemIds 必须且只能传一组")
        if len(chosen) > _MAX_BATCH_CODES:
            raise CustomException(msg=f"快麦批量查询一次最多 {_MAX_BATCH_CODES} 个编码")
        data = await self._call(
            "erp.item.list.get",
            {
                "outerIds": ",".join(str(x) for x in chosen) if outer_ids else None,
                "sysItemIds": ",".join(str(x) for x in chosen) if sys_item_ids else None,
                "returnSkus": return_skus,
            },
            action="批量核对商品编码",
            retry_connect=True,
        )
        rows = data.get("items") or []
        if not isinstance(rows, list):
            raise CustomException(msg="快麦批量商品返回格式异常")
        return rows

    async def add_or_update_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """新增／修改商品（erp.item.general.addorupdate），返回含 id / outerId / skus 的响应。

        调用方按官方字段构造：新增必填 itemRequestType、outerId、title；含规格时 skus
        必填，且 skus[] 内 propertiesName、outerId 必填；修改已存在商品传 id（系统主商品 ID），
        itemRequestType 修改时可不填。list/dict 字段（skus、extendPics 等）直接传 Python 对象，
        由 `_normalize_biz` 统一转 JSON 字符串。

        本方法不做「二次发布」判断：落库状态机、幂等与 UniqueConstraint 在业务层（ADR-0046）。
        """
        if not item.get("outerId") or not item.get("title"):
            raise CustomException(msg="快麦新增/修改商品：outerId 与 title 不能为空")
        return await self._call("erp.item.general.addorupdate", item, action="新增/修改商品")

    async def refresh_session(self) -> dict[str, Any]:
        """刷新会话（open.token.refresh）：官方要求一小时最多一次。

        **本期只实现不调用**（ADR-0046）：商品查询与发布链路一律不碰它，refreshToken 来自配置。
        该接口要求 multipart/form-data，故用 files= 触发 httpx 的 multipart 编码。
        本方法未纳入只读探针验证范围，接线前须按官方文档实测编码与返回；
        未接线前不要因为会话过期就在业务链路里自动调用。
        """
        token = settings.KUAIMAI_REFRESH_TOKEN
        if not token:
            raise CustomException(msg="快麦 ERP 未配置，缺少：KUAIMAI_REFRESH_TOKEN")
        params = _common_params("open.token.refresh", {"refreshToken": token})
        send_data = {k: v for k, v in params.items() if k != "refreshToken"}
        data = await request_json(
            "POST", _ROUTER, "快麦", data=send_data, files={"refreshToken": (None, token)}
        )
        if data.get("success") is False:
            trace = data.get("trace_id") or data.get("traceId") or "-"
            raise CustomException(
                msg=f"快麦刷新会话失败: [{data.get('code')}] {data.get('msg') or '未知错误'}（trace_id={trace}）"
            )
        return data
