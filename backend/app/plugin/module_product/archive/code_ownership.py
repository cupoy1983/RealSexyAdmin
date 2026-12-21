"""快麦商家编码归属。由快麦系统 ID 建立和读取历史编码。"""

from sqlalchemy import select

from app.core.exceptions import CustomException

from ..capture.pool_model import CodeOwner
from .model import ItemModel, ItemSkuModel


async def register_kuaimai_codes(db, codes):
    """接收已由快麦系统 ID 确认的编码，和档案同步共用事务。"""
    targets = {}
    for code, item_id, sku_id in codes:
        if not code or not item_id:
            continue
        key = code.casefold()
        previous = targets.setdefault(key, (code, item_id, sku_id))
        if previous[1:] != (item_id, sku_id):
            raise CustomException(msg=f"快麦编码 {code} 对应多个商品或规格")
    if not targets:
        return
    values = sorted(entry[0] for entry in targets.values())
    existing = {
        row.code.casefold(): (row.product_id, row.sku_id)
        for row in await db.scalars(select(CodeOwner).where(
            CodeOwner.owner_type == "kuaimai", CodeOwner.code.in_(values),
        ).order_by(CodeOwner.code).with_for_update())
    }
    for key, (code, item_id, sku_id) in sorted(targets.items()):
        if key not in existing:
            db.add(CodeOwner(owner_type="kuaimai", code=code, product_id=item_id, sku_id=sku_id))
        elif existing[key] != (item_id, sku_id):
            raise CustomException(msg=f"快麦编码 {code} 已归属于其他商品或规格")
    await db.flush()


async def lookup_kuaimai_code(db, code, *, by_sku, lock=False):
    owner = await db.get(CodeOwner, ("kuaimai", code))
    if owner is None or (owner.sku_id is not None) != by_sku:
        return None
    statement = select(ItemModel).where(
        ItemModel.sys_item_id == owner.product_id, ItemModel.is_deleted.is_(False),
    )
    item = await db.scalar(statement.with_for_update() if lock else statement)
    if item is None:
        return None
    sku = None
    if by_sku:
        statement = select(ItemSkuModel).where(
            ItemSkuModel.item_id == item.id, ItemSkuModel.sys_sku_id == owner.sku_id,
        )
        rows = (await db.scalars(statement.with_for_update() if lock else statement)).all()
        if len(rows) != 1:
            if rows:
                raise CustomException(msg="快麦规格 ID 对应多个档案，请人工核对")
            return None
        sku = rows[0]
    return {
        "item_id": item.id,
        "item_sku_id": sku.id if sku else None,
        "sys_item_id": str(item.sys_item_id),
        "sys_sku_id": str(sku.sys_sku_id) if sku else None,
        "product_code": item.outer_id,
        "sku_code": sku.sku_outer_id if sku else None,
        "historical_match": code.casefold() != (sku.sku_outer_id if sku else item.outer_id).casefold(),
    }
