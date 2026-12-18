from typing import Literal

from pydantic import ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import CustomException
from ..capture.pool_service import categories
from ..dianxiaomi_workflow import PlatformCategory
from .model import CategoryCatalog, CategoryMapping


Platform = Literal["aliexpress_full", "coupang"]


class Rule(PlatformCategory):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    code: str = Field(min_length=1, max_length=64)
    platform: Platform = "aliexpress_full"
    enabled: bool

    path: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def normalize(self):
        if self.platform == "aliexpress_full" and self.leaf_id:
            if not self.leaf_id.isascii() or not self.leaf_id.isdecimal():
                raise ValueError("请填写数字类目 ID")
            return self
        parts = [s.strip() for s in self.path.replace("＞", ">").split(">")]
        if len(parts) < 2 or not all(parts) or len(parts) > 12:
            raise ValueError("请用 > 分隔完整平台类目路径")
        self.path = " > ".join(parts)
        if len(self.path) > 512 or (self.leaf_id and not self.leaf_id.isascii()):
            raise ValueError("请检查类目路径长度或末级 ID")
        return self


async def rules(db, code=None, *, platform: Platform = "aliexpress_full"):
    query = select(CategoryMapping).where(CategoryMapping.platform == platform)
    if code is not None:
        query = query.where(CategoryMapping.category_code == code, CategoryMapping.enabled.is_(True))
    result = {}
    catalog = await db.get(CategoryCatalog, platform) if platform == "aliexpress_full" else None
    for row in await db.scalars(query.order_by(CategoryMapping.id)):
        path = row.path
        if row.leaf_id and catalog and row.enabled:
            path = resolve_path(catalog.nodes, row.leaf_id)
        item = dict(path=path, leaf_id=row.leaf_id)
        group = result.setdefault(row.category_code, {**item, "enabled": row.enabled, "choices": []})
        group["choices"].append(item)
    return result


async def read_all(db, platform: Platform = "aliexpress_full"):
    saved = await rules(db, platform=platform)
    return [{**item, **saved.get(item["code"], {})} for item in await categories(db)]


async def save(db, items):
    if len({item.platform for item in items}) != 1:
        raise CustomException(msg="一次只能保存同一平台的类目映射")
    if items[0].platform == "aliexpress_full" and any(item.leaf_id for item in items):
        catalog = await db.get(CategoryCatalog, "aliexpress_full")
        if not catalog:
            raise CustomException(msg="请先同步速卖通平台类目")
        for item in items:
            if item.leaf_id:
                item.path = resolve_path(catalog.nodes, item.leaf_id)
    valid = {item["code"] for item in await categories(db)}
    codes = {item.code for item in items}
    if not codes <= valid:
        raise CustomException(msg="产品库类目已停用或不是末级类目")
    groups = {}
    for item in items:
        group = groups.setdefault(item.code, {})
        if item.leaf_id in group:
            raise CustomException(msg=f"{item.code} 目标类目重复")
        group[item.leaf_id] = item
    for code, group in groups.items():
        if len(group) > 1 and (
            items[0].platform != "aliexpress_full" or "" in group
            or len({r.enabled for r in group.values()}) != 1
        ):
            raise CustomException(msg=f"{code} 多选仅支持速卖通末级 ID，启用状态须一致")
    try:
        for code, group in sorted(groups.items()):
            rows = await db.scalars(select(CategoryMapping).where(
                CategoryMapping.category_code == code, CategoryMapping.platform == items[0].platform
            ).with_for_update())
            existing = {row.leaf_id: row for row in rows}
            for key, item in group.items():
                row = existing.pop(key, None)
                if row is None:
                    row = CategoryMapping(category_code=code, platform=item.platform, leaf_id=key)
                    db.add(row)
                row.path, row.enabled = item.path, item.enabled
            for row in existing.values():
                await db.delete(row)
        await db.flush()
    except IntegrityError as exc:
        raise CustomException(msg="映射冲突，请刷新并核对类目编码") from exc


def resolve_path(nodes, leaf_id):
    if leaf_id not in nodes or not nodes[leaf_id][2]:
        raise CustomException(msg=f"末级分类 {leaf_id} 不存在或已变更，请重新选择")
    parts = []
    key = leaf_id
    while key != "0":
        if key not in nodes or len(parts) >= 12:
            raise CustomException(msg="平台类目树不完整，保留原数据")
        key, name, _ = nodes[key]
        parts.append(name)
    path = " > ".join(reversed(parts))
    if len(path) > 512:
        raise CustomException(msg="分类路径超过 512 字符")
    return path


async def catalog_data(db):
    row = await db.get(CategoryCatalog, "aliexpress_full")
    return {"nodes": row.nodes, "key": row.sync_key} if row else {"nodes": {}, "key": ""}


async def apply_catalog(db, key, nodes):
    if not nodes or not any(row[2] for row in nodes.values()):
        raise CustomException(msg="未获取末级分类，保留原数据")
    for identifier, (parent, name, leaf) in nodes.items():
        if not identifier.isdecimal() or identifier == "0" or not name or (
            parent != "0" and (parent not in nodes or nodes[parent][2])
        ):
            raise CustomException(msg="分类数据异常，保留原数据")
        if leaf:
            resolve_path(nodes, identifier)
    row = await db.get(CategoryCatalog, "aliexpress_full", with_for_update=True)
    if not row:
        row = CategoryCatalog(platform="aliexpress_full")
        db.add(row)
    row.sync_key, row.nodes = key, nodes
    await db.flush()
