"""写回引擎：编辑与停用走同一条落库先行状态机（ADR-0046、设计文档第六节）。

官方无按字段 PATCH、无删除商品接口，因此每次写回都提交完整字段集合并显式带 skus[]；
停用 = title「待删除」+ activeStatus=false + 全部规格停用，成功后本地硬删。
请求超时不盲目重试：失败态落库并提示先重新同步判存。
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.core.logger import logger
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient, is_item_not_found
from app.plugin.module_product.timing import timed

from .model import ItemModel, ItemSellerCatModel, ItemSkuModel, SellerCatModel

_DEACTIVATED_TITLE = "待删除"


@dataclass
class WriteBackResult:
    """写回结果：失败也随请求事务正常提交（pub_state=failed 要留给人修正后重试）。"""

    success: bool
    msg: str
    pub_state: str
    batch_id: str | None = None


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
    """写回前只判存（商品A47）：快麦已无此商品就报错，不比较 modified。

    快麦侧的外部改动由每天一次的手工同步兜底（商品A52），不在每次写回时校验；
    `km_modified` 降级为展示字段，不再作为写回门槛。
    """
    try:
        remote = await client.get_item(outer_id=item.outer_id)
    except CustomException as exc:
        if "20110" in str(exc):
            raise CustomException(msg="快麦侧已无此商品（编码不存在），可能已被删除，请同步后确认") from exc
        raise
    if not remote:
        raise CustomException(msg="快麦侧未查到此商品，可能已被删除，请同步后确认")


async def _delete_local_archive(db: AsyncSession, item: ItemModel) -> None:
    from app.plugin.module_product.mapping.model import SourceModel

    await db.execute(delete(SourceModel).where(SourceModel.sys_item_id == item.sys_item_id))
    await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item.id))
    await db.execute(delete(ItemSellerCatModel).where(ItemSellerCatModel.item_id == item.id))
    await db.execute(delete(ItemModel).where(ItemModel.id == item.id))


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
    # 商品A47：写回成功不再锁编辑，可反复修改；只有「正在写回中」才拦。

    client = KuaimaiClient(redis)
    if deactivate:
        try:
            remote = await client.get_item(sys_item_id=item.sys_item_id)
        except CustomException as exc:
            if not is_item_not_found(exc):
                raise
            from app.plugin.module_product.mapping.mirror import release_deleted_item_links

            released = await release_deleted_item_links(redis, db, client, [item.sys_item_id], confirmed=True)
            await _delete_local_archive(db, item)
            message = "快麦商品已删除，OA 档案及来源关联已清理"
            if not released:
                message += "。旧 1688 映射解绑待确认，请到映射管理核对"
            return WriteBackResult(
                success=True, msg=message, pub_state="success",
            )
        if not remote:
            raise CustomException(msg="未能确认快麦商品已删除，本地档案已保留，请同步后核对")
        if remote.get("outerId") and remote["outerId"] != item.outer_id:
            raise CustomException(msg="快麦商品编码已变更，请先同步商品档案后再删除")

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

    if not deactivate:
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
            msg=f"写回快麦失败：{exc!s}。可直接重试；若刚才因超时失败，重试前建议先在快麦里核对该商品当前值。",
            pub_state="failed",
        )

    # 商品A67：快麦停用成功后本地硬删，不保留软删除档案。
    item.pub_state = "success" if deactivate else "idle"
    item.title = title
    item.active_status = active
    item.last_writeback_at = now
    item.pending_payload = None
    if deactivate:
        await _delete_local_archive(db, item)
    await db.flush()
    return WriteBackResult(
        success=True,
        msg="快麦商品已停用，本地商品及来源关联已删除" if deactivate else "已保存并同步到快麦",
        pub_state="success" if deactivate else "idle",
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
) -> dict[str, Any]:
    """新增报文：itemRequestType 固定 0，sellerCids 只放一个末级 cid；销售价不填（商品A23）。

    图片按商品A27 只传主图与规格图：商品级 picPath、规格级 skus[].picPath；
    不传 `extendPics`（商品A30 不要辅图）。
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


@timed("erp.code_check_or_recovery")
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
# 只读实测：三个读接口都回显 picPath 与 skus[].skuPicPath，都不回显 extendPics；
# 商品A30 已定不要辅图，因此回读只覆盖主图与规格图，不碰 extend_pics。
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


def read_sku_image(row: dict[str, Any], main_pic: str | None) -> str | None:
    """Ignore the main image fallback returned on a SKU without its own image."""
    return next(
        (pic for key in ("skuPicPath", "picPath") if (pic := _usable_pic(row.get(key))) and pic != main_pic),
        None,
    )


def apply_readback_images(
    item: ItemModel,
    skus: list[ItemSkuModel],
    remote: dict[str, Any] | None,
) -> list[str]:
    """用快麦返回的图片字段校正本地从属副本，返回被校正的字段名（纯函数，便于单测）。

    只覆盖读得到的字段：主图 `picPath`、按 `skuOuterId` 精确匹配的 `skuPicPath`。
    商品A30 已定不要辅图，`extend_pics` 不在回读范围、也不会被清空。
    无匹配编码的规格不猜位置、不覆盖。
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
            sku_pic = read_sku_image(row, main_pic or _usable_pic(item.pic_path))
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


@timed("erp.image_readback")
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
) -> ItemModel:
    """新增发布：判存 → 调快麦 → 拿 sysItemId → 落库（主档、规格、类目关联）→ 回读图片。

    写回前撞号直接报错提示重试（商品A20）；请求失败／超时先按 outerId 判存，
    不盲目重试；快麦已受理却拿不到 ID 时不落库，提示重新同步核对。
    图片只传主图与规格图（商品A27／A30，不传辅图），落库后按商品A29 回读快麦图片校正本地副本。
    """
    payload = build_create_payload(
        outer_id=outer_id, title=title, seller_cat_cid=cat.cid, skus=skus,
        purchase_price=purchase_price, weight=weight, period_cast=period_cast,
        pic_path=pic_path,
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
    # 回读失败不影响发布结果；商品A30 不要辅图，回读只覆盖主图与规格图。
    await _readback_images(client, outer_id, item, sku_models)
    await db.flush()
    return item
