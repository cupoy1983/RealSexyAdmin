"""根据已核对的产品库资料准备快麦建档报文。"""

from functools import lru_cache
from os import getenv

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select

from app.config.path_conf import ENV_DIR
from app.core.exceptions import CustomException
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SellerCatModel
from app.plugin.module_product.library.service import ProductTransfer, get_product, transfer_data


class PreparationSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=True)
    ORDER_DROPSHIP_PREPARATION_ENABLED: str = "0"
    ORDER_DROPSHIP_CATEGORY_ROOT_ID: str = ""


@lru_cache
def preparation_settings() -> PreparationSettings:
    env_file = ENV_DIR / f".env.{getenv('ENVIRONMENT', 'dev')}"
    return PreparationSettings(_env_file=env_file)


def preparation_enabled() -> bool:
    return preparation_settings().ORDER_DROPSHIP_PREPARATION_ENABLED == "1"


def category_root():
    value = preparation_settings().ORDER_DROPSHIP_CATEGORY_ROOT_ID
    return int(value) if value.isdecimal() and len(value) <= 18 and int(value) > 0 else None


async def prepare_archive(db, product, category_root):
    if not product["auto_purchase_allowed"]:
        raise CustomException(msg="产品资料停用或改码未核验")
    path = product.get("category_path") or []
    names = [node.get("name") for node in path if isinstance(node, dict)]
    if len(names) != len(path) or not names or any(not name for name in names) or not category_root:
        raise CustomException(msg="未核实产品库分类或快麦代发根分类")
    root = await db.scalar(select(SellerCatModel.cid).where(
        SellerCatModel.cid == category_root, SellerCatModel.parent_cid == 0,
        SellerCatModel.is_deleted.is_(False), SellerCatModel.is_inferred.is_(False),
    ))
    if root is None:
        raise CustomException(msg="已配置的快麦代发根分类无效")
    parent = category_root
    for name in names:
        matches = list(await db.scalars(select(SellerCatModel).where(
            SellerCatModel.parent_cid == parent, SellerCatModel.name == name, SellerCatModel.is_deleted.is_(False),
            SellerCatModel.is_inferred.is_(False),
        )))
        if len(matches) != 1:
            raise CustomException(msg="快麦对应的分类路径不存在或不唯一")
        parent = matches[0].cid
    if await db.scalar(select(SellerCatModel.cid).where(
        SellerCatModel.parent_cid == parent, SellerCatModel.is_deleted.is_(False),
    ).limit(1)):
        raise CustomException(msg="快麦分类不是叶子分类")
    row = await get_product(db, product["product_id"])
    skus = {s["sku_code"]: s for s in product["skus"]}
    if not skus or any(s["original_price"] is None for s in skus.values()):
        raise CustomException(msg="产品库规格或原始采集价缺失")
    if any(s["is_active"] and not (s["source_sku_id"] and s["source_spec_id"]) for s in skus.values()):
        raise CustomException(msg="有效规格缺少已核验的 1688 来源标识")
    if await db.scalar(select(ItemModel.id).where(ItemModel.outer_id == product["product_code"]).limit(1)) or await db.scalar(
        select(ItemSkuModel.id).where(ItemSkuModel.sku_outer_id.in_(skus)).limit(1)
    ):
        raise CustomException(msg="商品或规格编码在快麦档案中已存在，需先核对归属")
    data = transfer_data(row, ProductTransfer(seller_cat_cid=parent, sku_codes=list(skus)))
    costs = []
    for index, code in enumerate(data._library_codes[1]):
        cost = skus[code]["original_price"]
        data.skus[index].purchase_price = float(cost) if cost is not None else None
        if cost is not None:
            costs.append(cost)
    data.purchase_price = float(max(costs)) if costs else None
    data._dropship_transfer = True
    data.auto_mapping = True
    return data
