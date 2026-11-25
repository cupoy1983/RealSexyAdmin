"""写回引擎：编辑与停用走同一条落库先行状态机（ADR-0046、设计文档第六节）。

官方无按字段 PATCH、无删除商品接口，因此每次写回都提交完整字段集合并显式带 skus[]；
停用 = title「待删除」+ activeStatus=false + 全部规格停用，本地软删。
请求超时不盲目重试：失败态落库并提示先重新同步判存。
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.core.logger import logger
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

from .model import ItemModel, ItemSellerCatModel, ItemSkuModel, SellerCatModel

_DEACTIVATED_TITLE = "待删除"


@dataclass
class WriteBackResult:
    """写回结果：失败也随请求事务正常提交（pub_state=failed 要留给人修正后重试）。"""

    success: bool
    msg: str
    pub_state: str
    batch_id: str | None = None


def _to_ts(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        number = int(float(text))
        return number if number > 0 else None
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text[:19], fmt).timestamp())
        except ValueError:
            continue
    return None


def _numeric(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _build_payload(item: ItemModel, skus: list[ItemSkuModel], *, title: str, active: int) -> dict[str, Any]:
    """完整可重放字段集合：读写方向在这里显式换算（sellingPrice←priceOutput 等）。"""
    payload: dict[str, Any] = {
        "outerId": item.outer_id,
        "title": title,
        "activeStatus": active,
        "skus": [],
    }
    if item.sys_item_id:
        payload["id"] = item.sys_item_id  # 修改定位用，不能靠编码重复覆盖
    if item.pic_path is not None:
        payload["picPath"] = item.pic_path
    if item.extend_pics:
        payload["extendPics"] = item.extend_pics
    price = _numeric(item.price_output)
    if price is not None:
        payload["sellingPrice"] = price
    cost = _numeric(item.purchase_price)
    if cost is not None:
        payload["purchasePrice"] = cost
    weight = _numeric(item.weight)
    if weight is not None:
        payload["weight"] = weight
    if item.period_cast is not None:
        payload["periodCast"] = int(item.period_cast)

    for sku in skus:
        row: dict[str, Any] = {
            "outerId": sku.sku_outer_id,
            "propertiesName": sku.properties_name,
            "activeStatus": sku.active_status,
        }
        if sku.sys_sku_id:
            row["id"] = sku.sys_sku_id
        if sku.sku_pic_path is not None:
            row["picPath"] = sku.sku_pic_path
        sku_price = _numeric(sku.price_output)
        if sku_price is not None:
            row["sellingPrice"] = sku_price
        sku_cost = _numeric(sku.purchase_price)
        if sku_cost is not None:
            row["purchasePrice"] = sku_cost
        sku_weight = _numeric(sku.weight)
        if sku_weight is not None:
            row["weight"] = sku_weight
        payload["skus"].append(row)
    return payload


async def _precheck(client: KuaimaiClient, item: ItemModel) -> None:
    """写回前判存与冲突预检：远程已变/已不存在都必须先重新同步，不覆盖外部改动。"""
    try:
        remote = await client.get_item(outer_id=item.outer_id)
    except CustomException as exc:
        if "20110" in str(exc):
            raise CustomException(msg="快麦侧已无此商品（编码不存在），请先重新同步该根类目") from exc
        raise
    if not remote:
        raise CustomException(msg="快麦侧未查到此商品，请先重新同步该根类目")
    remote_modified = _to_ts(remote.get("modified"))
    if remote_modified and item.km_modified and remote_modified > item.km_modified:
        raise CustomException(msg="快麦侧商品已变更，请先重新同步该根类目")


async def writeback(
    auth: AuthSchema,
    db: AsyncSession,
    redis: Redis,
    item_id: int,
    *,
    patches: dict[str, Any] | None = None,
    sku_patches: dict[int, dict[str, Any]] | None = None,
    deactivate: bool = False,
) -> WriteBackResult:
    """编辑（deactivate=False）或停用（deactivate=True）写回快麦。

    前置拒绝（不存在/状态冲突/远程已变）抛 CustomException，此时无状态变更，事务回滚即可。
    快麦调用失败则把 failed 态正常落库再返回失败结果，由 controller 转 ErrorResponse。
    """
    item = await db.get(ItemModel, item_id)
    if item is None or item.is_deleted:
        raise CustomException(msg="该商品不存在或已停用")
    if item.pub_state in ("pending", "committed"):
        raise CustomException(msg="该商品正在写回中，请等待结果后再操作")
    if item.pub_state == "success":
        raise CustomException(msg="该商品已写回成功，禁止再次写回")

    skus = list(
        (await db.scalars(select(ItemSkuModel).where(ItemSkuModel.item_id == item_id).order_by(ItemSkuModel.ordinal))).all()
    )
    if not skus:
        raise CustomException(msg="该商品没有规格明细，无法构造完整写回报文，请先重新同步")

    # 应用编辑值到本地副本：失败态也要保留编辑意图，供人工修正后重新提交
    for key, value in (patches or {}).items():
        if value is not None and hasattr(item, key):
            setattr(item, key, value)
    for sku in skus:
        for key, value in (sku_patches or {}).get(sku.id, {}).items():
            if value is not None and hasattr(sku, key):
                setattr(sku, key, value)

    if deactivate:
        for sku in skus:
            sku.active_status = 0  # 停用连带全部规格：必须在构造 payload 前改，否则报文里仍是启用态

    title = _DEACTIVATED_TITLE if deactivate else str(item.title or "")
    if not title:
        raise CustomException(msg="商品名称不能为空")
    active = 0 if deactivate else int(item.active_status)
    payload = _build_payload(item, skus, title=title, active=active)

    client = KuaimaiClient(redis)
    await _precheck(client, item)

    item.pub_state = "pending"
    item.pending_payload = payload
    await db.flush()
    item.pub_state = "committed"
    await db.flush()

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        await client.add_or_update_item(payload)
    except Exception as exc:
        item.pub_state = "failed"
        item.last_writeback_at = now
        await db.flush()
        return WriteBackResult(
            success=False,
            msg=f"写回快麦失败：{exc!s}。若因超时不确定是否已生效，请先重新同步该根类目核对，不要直接重试。",
            pub_state="failed",
        )

    item.pub_state = "success"
    item.title = title
    item.active_status = active
    item.last_writeback_at = now
    item.pending_payload = None
    if deactivate:
        item.status = 1
        item.is_deleted = True
        item.deleted_time = datetime.now()
        item.deleted_id = auth.user.id or None
    await db.flush()
    return WriteBackResult(
        success=True,
        msg="已停用并同步到快麦" if deactivate else "已保存并同步到快麦",
        pub_state="success",
    )


# ---------------------------------------------------------------------------
# 新增发布（ADR-0046 决策 7／12，商品A8–A20）
# 与编辑的关键差异：sys_item_id 非空且唯一，只有快麦新增成功后才返回，
# 因此必须「先调快麦拿 id → 再落库」，不能套用落库先行标 pending 的状态机。
# ---------------------------------------------------------------------------


_TRAILING_SEQ = re.compile(r"^(.*?)(\d{3})$")


def infer_code_prefix(codes: list[str]) -> str | None:
    """按叶子类目下存量主商家编码反推前缀：去掉末尾 3 位数字序号（商品A17 自动设置）。

    实测 24 个有商品的叶子类目全部唯一、无冲突（NY-FJB／SM-ZCS／JS-BYT／QTCR …）。
    多前缀冲突或无有效编码时返回 None，不自动写，避免生成错误编码，留给管理员手工兜底。
    """
    guesses = [
        m.group(1)
        for code in codes
        if isinstance(code, str) and (m := _TRAILING_SEQ.match(code)) and m.group(1)
    ]
    if not guesses:
        return None
    if len(Counter(guesses)) > 1:
        return None
    return guesses[0]


def next_outer_id(prefix: str, existing: list[str]) -> str:
    """主商家编码＝前缀 + 3 位序号；序号取本地副本里该前缀已用最大值 +1（纯函数，便于单测）。"""
    max_seq = 0
    for code in existing:
        if not isinstance(code, str) or not code.startswith(prefix):
            continue
        suffix = code[len(prefix):]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return f"{prefix}{max_seq + 1:03d}"


def sku_outer_id(master: str, ordinal: int) -> str:
    """规格商家编码＝主编码 + '-' + 两位序号（存量实测 SM-ZCS001-01）。"""
    return f"{master}-{ordinal:02d}"


def build_create_payload(
    *,
    outer_id: str,
    title: str,
    seller_cat_cid: int,
    skus: list[dict[str, Any]],
    purchase_price: float | None = None,
    weight: float | None = None,
    period_cast: int | None = None,
    pic_path: str | None = None,
    extend_pics: list[str] | None = None,
) -> dict[str, Any]:
    """新增报文：itemRequestType 固定 0，sellerCids 只放一个末级 cid；销售价不填（商品A23）。

    图片按商品A27 原样传 URL：商品级 picPath／extendPics（≤10），规格级 skus[].picPath。
    """
    payload: dict[str, Any] = {
        "itemRequestType": 0,
        "outerId": outer_id,
        "title": title,
        "activeStatus": 1,
        "sellerCids": [seller_cat_cid],
        "skus": [],
    }
    if purchase_price is not None:
        payload["purchasePrice"] = float(purchase_price)
    if weight is not None:
        payload["weight"] = float(weight)
    if period_cast is not None:
        payload["periodCast"] = int(period_cast)
    if pic_path:
        payload["picPath"] = pic_path
    if extend_pics:
        payload["extendPics"] = list(extend_pics[:10])
    for row in skus:
        sku: dict[str, Any] = {
            "outerId": row["sku_outer_id"],
            "propertiesName": row["properties_name"],
            "activeStatus": 1,
        }
        if row.get("purchase_price") is not None:
            sku["purchasePrice"] = float(row["purchase_price"])
        if row.get("weight") is not None:
            sku["weight"] = float(row["weight"])
        if row.get("sku_pic_path"):
            sku["picPath"] = row["sku_pic_path"]
        payload["skus"].append(sku)
    return payload


def _sys_item_id(value: dict[str, Any] | None) -> int | None:
    """快麦新增响应结构未实测：在响应体、data、item 三层里容错找 sysItemId / id / itemId。"""
    root = value if isinstance(value, dict) else {}
    for container in (root, root.get("data"), root.get("item")):
        if not isinstance(container, dict):
            continue
        for key in ("sysItemId", "id", "itemId"):
            raw = container.get(key)
            if isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)) and int(raw) > 0:
                return int(raw)
            if isinstance(raw, str) and raw.strip().isdigit() and int(raw) > 0:
                return int(raw)
    return None


async def find_remote_item(client: KuaimaiClient, outer_id: str) -> dict[str, Any] | None:
    """按主商家编码判存：code=20110 视为不存在，其它异常照抛（决策 6 口径）。"""
    try:
        return await client.get_item(outer_id=outer_id)
    except CustomException as exc:
        if "20110" in str(exc):
            return None
        raise


# ---------------------------------------------------------------------------
# 发布后回读（ADR-0046 决策 13c／商品A29 选项一）
# 只读实测：三个读接口都回显 picPath 与 skus[].skuPicPath，但都不回显 extendPics；
# 无图时快麦返回占位图路径，不能用它覆盖发布时提交的真实 URL。
# ---------------------------------------------------------------------------

_NO_PIC_PATH = "/resources/css/build/images/no_pic.png"


def _usable_pic(value: Any) -> str | None:
    """空值／非字符串／快麦占位图都不算可用图片，不参与覆盖。"""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url or url == _NO_PIC_PATH:
        return None
    return url


def apply_readback_images(
    item: ItemModel,
    skus: list[ItemSkuModel],
    remote: dict[str, Any] | None,
) -> list[str]:
    """用快麦返回的图片字段校正本地从属副本，返回被校正的字段名（纯函数，便于单测）。

    只覆盖读得到的字段：主图 `picPath`、按 `skuOuterId` 精确匹配的 `skuPicPath`。
    `extendPics` 快麦读接口不回显，辅图一律**保留发布时提交的 URL，不因缺字段清空**
    （口径待商品A30，不自行改判）。无匹配编码的规格不猜位置、不覆盖。
    """
    if not isinstance(remote, dict):
        return []
    main_pic = _usable_pic(remote.get("picPath"))
    sku_updates: dict[str, str] = {}
    rows = remote.get("skus")
    if isinstance(rows, list):
        by_code: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = row.get("skuOuterId") or row.get("outerId")
            if isinstance(code, str) and code.strip():
                by_code[code.strip()] = row
        for sku in skus:
            row = by_code.get(sku.sku_outer_id)
            if row is None:
                continue
            sku_pic = _usable_pic(row.get("skuPicPath") or row.get("picPath"))
            if sku_pic is not None and sku_pic != sku.sku_pic_path:
                sku_updates[sku.sku_outer_id] = sku_pic

    # 全部算完再赋值，避免中途异常留下半套状态
    changed: list[str] = []
    if main_pic is not None and main_pic != item.pic_path:
        item.pic_path = main_pic
        changed.append("pic_path")
    for sku in skus:
        value = sku_updates.get(sku.sku_outer_id)
        if value is not None:
            sku.sku_pic_path = value
            changed.append(f"sku:{sku.sku_outer_id}")
    return changed


async def _readback_images(
    client: KuaimaiClient,
    outer_id: str,
    item: ItemModel,
    skus: list[ItemSkuModel],
) -> None:
    """发布成功后回读一次；回读失败或超时都只记日志，绝不影响已成功的发布结果。"""
    try:
        remote = await client.get_item(outer_id=outer_id, whether_return_purchase=1)
        changed = apply_readback_images(item, skus, remote)
    except Exception as exc:  # 只读动作失败不能把发布结果改成失败
        logger.warning("商品 {} 发布成功但图片回读失败，本地保留提交值：{}", outer_id, exc)
        return
    if changed:
        logger.info("商品 {} 发布后回读校正图片字段：{}", outer_id, "、".join(changed))


async def publish_new_item(
    auth: AuthSchema,
    db: AsyncSession,
    redis: Redis,
    *,
    cat: SellerCatModel,
    cat_path: list[str],
    root_cid: int | None,
    outer_id: str,
    title: str,
    skus: list[dict[str, Any]],
    purchase_price: float | None = None,
    weight: float | None = None,
    period_cast: int | None = None,
    pic_path: str | None = None,
    extend_pics: list[str] | None = None,
) -> ItemModel:
    """新增发布：判存 → 调快麦 → 拿 sysItemId → 落库（主档、规格、类目关联）→ 回读图片。

    写回前撞号直接报错提示重试（商品A20）；请求失败／超时先按 outerId 判存，
    不盲目重试；快麦已受理却拿不到 ID 时不落库，提示重新同步核对。
    图片 URL 原样提交（商品A27），落库后按商品A29 选项一回读快麦图片校正本地副本。
    """
    payload = build_create_payload(
        outer_id=outer_id, title=title, seller_cat_cid=cat.cid, skus=skus,
        purchase_price=purchase_price, weight=weight, period_cast=period_cast,
        pic_path=pic_path, extend_pics=extend_pics,
    )
    client = KuaimaiClient(redis)
    if await find_remote_item(client, outer_id) is not None:
        raise CustomException(
            msg=f"主商家编码 {outer_id} 在快麦已存在（本地序号落后或并发提交），请重试：重试会重新取本地最大序号 +1"
        )

    sys_item_id: int | None = None
    try:
        resp = await client.add_or_update_item(payload)
    except Exception as exc:
        # 超时不等于失败：先判存，确认快麦侧确实没有才允许重试。
        remote = await find_remote_item(client, outer_id)
        if remote is None:
            raise CustomException(msg=f"新增写回快麦失败：{exc!s}；已确认快麦侧不存在该编码，可重试") from exc
        sys_item_id = _sys_item_id(remote)
    else:
        sys_item_id = _sys_item_id(resp)
        if sys_item_id is None:
            remote = await find_remote_item(client, outer_id)
            sys_item_id = _sys_item_id(remote)
    if sys_item_id is None:
        raise CustomException(
            msg="快麦已受理新增但拿不到商品ID，本地无法落库；请重新同步该根类目核对，不要直接重试"
        )

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    uid = auth.user.id or None
    full_name = json.dumps(cat_path, ensure_ascii=False)
    item = ItemModel(
        sys_item_id=sys_item_id,
        outer_id=outer_id,
        title=title,
        pic_path=pic_path,
        extend_pics=list(extend_pics[:10]) if extend_pics else None,
        purchase_price=purchase_price,
        weight=weight,
        period_cast=period_cast,
        item_request_type=0,
        active_status=1,
        root_cid=root_cid,
        seller_cats_snapshot=[{"cid": cat.cid, "fullName": full_name}],
        pub_state="idle",  # 与同步副本一致，保证新增后可编辑一次
        last_writeback_at=now,
        status=0,
        created_id=uid,
        updated_id=uid,
    )
    db.add(item)
    await db.flush()

    sku_models: list[ItemSkuModel] = []
    for ordinal, row in enumerate(skus, start=1):
        sku = ItemSkuModel(
            item_id=item.id,
            sku_outer_id=row["sku_outer_id"],
            properties_name=row["properties_name"],
            purchase_price=row.get("purchase_price"),
            weight=row.get("weight"),
            sku_pic_path=row.get("sku_pic_path"),
            active_status=1,
            ordinal=ordinal,
        )
        db.add(sku)
        sku_models.append(sku)
    # 关联表写末级 cid + 完整路径：点父类目时 _subtree_cids 会带出这个末级 cid，
    # 与写回快麦只放一个 sellerCids 是两件事（ADR-0046 决策 11／12）。
    db.add(ItemSellerCatModel(
        item_id=item.id,
        seller_cat_cid=cat.cid,
        full_name_path=full_name,
        ordinal=0,
        is_leaf=True,
    ))
    await db.flush()
    # 商品A29 选项一：发布成功后立即按 outerId 回读一次快麦图片，写回本地从属副本。
    # 回读失败不影响发布结果；extendPics 快麦读接口不回显，辅图保留提交值（待商品A30）。
    await _readback_images(client, outer_id, item, sku_models)
    await db.flush()
    return item
