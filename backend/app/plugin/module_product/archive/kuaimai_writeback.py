"""写回引擎：编辑与停用走同一条落库先行状态机（ADR-0046、设计文档第六节）。

官方无按字段 PATCH、无删除商品接口，因此每次写回都提交完整字段集合并显式带 skus[]；
停用 = title「待删除」+ activeStatus=false + 全部规格停用，本地软删。
请求超时不盲目重试：失败态落库并提示先重新同步判存。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

from .model import ItemModel, ItemSkuModel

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
