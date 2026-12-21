"""商品只关联各独立路径最深的分类。用节点元组比较，避免同名和分隔符歧义。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CustomException

from .model import SellerCatModel

CategoryPath = tuple[str, ...]


async def category_paths(db: AsyncSession) -> dict[int, CategoryPath]:
    rows = await db.execute(select(
        SellerCatModel.cid, SellerCatModel.parent_cid, SellerCatModel.name,
    ).where(SellerCatModel.is_deleted.is_(False)))
    nodes = {cid: (parent, name) for cid, parent, name in rows}
    paths = {}
    for cid in nodes:
        names = []
        seen = set()
        current = cid
        while current:
            if current in seen or current not in nodes:
                raise CustomException(msg=f"分类 {cid} 的父级缺失或存在循环，请核对分类树")
            seen.add(current)
            current, name = nodes[current]
            names.append(name)
        paths[cid] = tuple(reversed(names))
    return paths


def deepest_paths(paths: list[list[str]]) -> set[CategoryPath]:
    unique = {tuple(path) for path in paths if path}
    ancestors = {path[:i] for path in unique for i in range(1, len(path))}
    return unique - ancestors
