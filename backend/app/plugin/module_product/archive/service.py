"""商品档案服务层：查询编排 + 同步/写回调用。新增按 ADR-0046 决策 7 阻塞。"""

from collections import defaultdict
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema, PageResultSchema
from app.core.exceptions import CustomException
from app.utils.common_util import search_to_dict

from .crud import ItemCRUD
from .kuaimai_sync import fetch_live_root_cats, manual_sync
from .kuaimai_writeback import writeback
from .model import ItemModel, ItemSellerCatModel, ItemSkuModel, SellerCatModel
from .schema import (
    ItemOutSchema,
    ItemQueryParam,
    ItemSkuOutSchema,
    ItemUpdateSchema,
    SellerCatNodeSchema,
)

_CODE_RULE_BLOCK_MSG = "主商家编码前缀与自增规则尚未给出（ADR-0046 决策 7），本期不实现新增；请在快麦 ERP 新建后同步"


class ProductArchiveService:
    """商品档案服务"""

    def __init__(self, auth: AuthSchema, db: AsyncSession, redis: Redis) -> None:
        self.auth = auth
        self.db = db
        self.redis = redis

    async def root_cats(self) -> list[dict[str, Any]]:
        """已落库的一级根类目（同步下拉用）；未同步过返回空列表。"""
        roots = list(
            (
                await self.db.scalars(
                    select(SellerCatModel).where(
                        SellerCatModel.parent_cid == 0,
                        SellerCatModel.is_deleted.is_(False),
                    ).order_by(SellerCatModel.cid)
                )
            ).all()
        )
        if not roots:
            return []
        counts = dict(
            (
                await self.db.execute(
                    select(SellerCatModel.root_cid, func.count())
                    .where(SellerCatModel.root_cid.is_not(None), SellerCatModel.is_deleted.is_(False))
                    .group_by(SellerCatModel.root_cid)
                )
            ).all()
        )
        return [
            {"cid": r.cid, "name": r.name, "child_count": counts.get(r.cid, 0)}
            for r in roots
        ]

    async def remote_root_cats(self) -> list[dict[str, Any]]:
        """快麦实时一级根类目（同步下拉用）；不读本地副本。"""
        return await fetch_live_root_cats(self.redis)

    async def cat_tree(self) -> list[SellerCatNodeSchema]:
        """左树：按 parent_cid 组装，支持点击展开子类目（B4）。"""
        rows = list(
            (
                await self.db.scalars(
                    select(SellerCatModel).where(SellerCatModel.is_deleted.is_(False)).order_by(
                        SellerCatModel.level, SellerCatModel.sort_order, SellerCatModel.cid
                    )
                )
            ).all()
        )
        by_parent: dict[int, list[SellerCatModel]] = defaultdict(list)
        for row in rows:
            by_parent[row.parent_cid].append(row)

        def build(row: SellerCatModel, visited: frozenset[int]) -> SellerCatNodeSchema:
            if row.id in visited:
                return SellerCatNodeSchema(
                    cid=row.cid, parent_cid=row.parent_cid, name=row.name, level=row.level,
                    full_name_path=row.full_name_path, root_cid=row.root_cid,
                    is_inferred=bool(row.is_inferred),
                )
            next_visited = visited | {row.id}
            return SellerCatNodeSchema(
                cid=row.cid, parent_cid=row.parent_cid, name=row.name, level=row.level,
                full_name_path=row.full_name_path, root_cid=row.root_cid,
                is_inferred=bool(row.is_inferred),
                children=[build(child, next_visited) for child in by_parent.get(row.cid, [])],
            )

        return [build(root, frozenset()) for root in by_parent.get(0, [])]

    async def _subtree_cids(self, root_cid: int) -> list[int]:
        """类目自身 + 所有后代 cid（按 parent_cid 逐层下探；本域类目仅 3 层，最多几轮查询）。"""
        result = [root_cid]
        frontier = [root_cid]
        visited = {root_cid}
        while frontier:
            children = list(
                (
                    await self.db.scalars(
                        select(SellerCatModel.cid).where(
                            SellerCatModel.parent_cid.in_(frontier),
                            SellerCatModel.is_deleted.is_(False),
                        )
                    )
                ).all()
            )
            next_frontier = [c for c in children if c not in visited]
            if not next_frontier:
                break
            visited.update(next_frontier)
            result.extend(next_frontier)
            frontier = next_frontier
        return result

    async def _fill_details(self, items: list[ItemOutSchema]) -> None:
        """批量补 SKU 与分类路径，避免逐行访问触发 N+1 / MissingGreenlet。"""
        if not items:
            return
        ids = [item.id for item in items if item.id]
        sku_map: dict[int, list[ItemSkuOutSchema]] = defaultdict(list)
        for sku in (
            await self.db.scalars(
                select(ItemSkuModel).where(ItemSkuModel.item_id.in_(ids)).order_by(ItemSkuModel.ordinal)
            )
        ).all():
            sku_map[sku.item_id].append(ItemSkuOutSchema.model_validate(sku))
        path_map: dict[int, list[str]] = defaultdict(list)
        for path in (
            await self.db.scalars(
                select(ItemSellerCatModel).where(ItemSellerCatModel.item_id.in_(ids)).order_by(
                    ItemSellerCatModel.ordinal
                )
            )
        ).all():
            path_map[path.item_id].append(path.full_name_path)
        for item in items:
            item.skus = sku_map.get(item.id, [])
            item.cat_paths = path_map.get(item.id, [])

    async def page(
        self,
        page_no: int,
        page_size: int,
        search: ItemQueryParam | None = None,
        order_by: list[dict[str, str]] | None = None,
    ) -> PageResultSchema[ItemOutSchema]:
        seller_cat_cid = search.seller_cat_cid if search else None
        where = search_to_dict(search, {}) or {}
        # 类目联动：先取该类目整棵子树（含自身）的 cid，再按关联表过滤商品 id，
        # 注入 id in 条件。点父类目要带出子类目下的商品，故不能只按单个 cid 过滤。
        where.pop("seller_cat_cid", None)
        if seller_cat_cid is not None:
            subtree_cids = await self._subtree_cids(seller_cat_cid)
            ids = list(
                (
                    await self.db.scalars(
                        select(ItemSellerCatModel.item_id).where(
                            ItemSellerCatModel.seller_cat_cid.in_(subtree_cids)
                        )
                    )
                ).all()
            )
            where["id"] = ("in", ids)
        result: PageResultSchema[ItemOutSchema] = await ItemCRUD(self.auth, self.db).page(
            offset=(page_no - 1) * page_size,
            limit=page_size,
            order_by=order_by or [{"id": "asc"}],
            search=where,
            out_schema=ItemOutSchema,
        )
        await self._fill_details(result.items)
        return result

    async def detail(self, id: int) -> ItemOutSchema:
        obj = await self.db.get(ItemModel, id)
        if obj is None or obj.is_deleted:
            raise CustomException(msg="该商品不存在或已停用")
        out = ItemOutSchema.model_validate(obj)
        await self._fill_details([out])
        return out

    async def sync(self, root_cid: int) -> dict[str, Any]:
        return await manual_sync(self.auth, self.db, self.redis, root_cid)

    async def update(self, id: int, data: ItemUpdateSchema) -> Any:
        patches: dict[str, Any] = data.model_dump(exclude_unset=True, exclude_none=True, exclude={"skus"})
        sku_patches: dict[int, dict[str, Any]] = {}
        for sku in data.skus or []:
            sku_patches[sku.id] = sku.model_dump(exclude_unset=True, exclude_none=True, exclude={"id"})
        return await writeback(
            self.auth, self.db, self.redis, id, patches=patches, sku_patches=sku_patches
        )

    async def deactivate(self, id: int) -> Any:
        return await writeback(self.auth, self.db, self.redis, id, deactivate=True)

    async def create(self) -> None:
        """新增被编码规则阻塞：不写库、不调快麦、不给临时编码（ADR-0046 决策 7）。"""
        raise CustomException(msg=_CODE_RULE_BLOCK_MSG)

    async def seller_cat_count(self) -> int:
        return int(
            await self.db.scalar(
                select(func.count()).select_from(SellerCatModel).where(SellerCatModel.is_deleted.is_(False))
            )
            or 0
        )
