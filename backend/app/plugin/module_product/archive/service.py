"""商品档案服务层：查询编排 + 同步／写回调用（新增按 ADR-0046 决策 7／12 实现）。"""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema, PageResultSchema
from app.core.exceptions import CustomException
from app.utils.common_util import search_to_dict

from .crud import ItemCRUD
from .kuaimai_sync import fetch_live_root_cats, manual_sync
from .kuaimai_writeback import (
    infer_code_prefix,
    next_outer_id,
    publish_new_item,
    sku_outer_id,
    writeback,
)
from .model import ItemModel, ItemSellerCatModel, ItemSkuModel, SellerCatModel, SyncBatchModel
from .schema import (
    ItemCreateSchema,
    ItemOutSchema,
    ItemQueryParam,
    ItemSkuOutSchema,
    ItemUpdateSchema,
    SellerCatNodeSchema,
)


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
        """左树：按 parent_cid 组装，支持点击展开子类目；末级节点带编码前缀。"""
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
            common = {
                "cid": row.cid, "parent_cid": row.parent_cid, "name": row.name, "level": row.level,
                "full_name_path": row.full_name_path, "root_cid": row.root_cid,
                "is_inferred": bool(row.is_inferred), "code_prefix": row.code_prefix or "",
                "is_leaf": not by_parent.get(row.cid, []),
            }
            if row.id in visited:
                return SellerCatNodeSchema(**common)
            next_visited = visited | {row.id}
            return SellerCatNodeSchema(
                **common,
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
        result = await manual_sync(self.auth, self.db, self.redis, root_cid)
        # 商品A17：同步重建后按本次落库的存量商品编码自动补齐叶子类目前缀（幂等、只填空）。
        result["prefix_auto_fill"] = await self.auto_fill_cat_prefixes()
        return result

    async def sync_status(self) -> dict[str, Any]:
        """最近一次成功同步的时间（商品A52：编辑前提醒用，不阻断编辑）。

        同步是手工低频动作，每天点一次即可；超过 24 小时或从未同步过就返回 `stale=True`。
        """
        last: datetime | None = await self.db.scalar(
            select(SyncBatchModel.created_time)
            .where(
                SyncBatchModel.status == "success",
                SyncBatchModel.is_deleted.is_(False),
            )
            .order_by(SyncBatchModel.created_time.desc())
            .limit(1)
        )
        if last is None:
            return {"last_success_at": None, "hours_since": None, "stale": True}
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        hours = (datetime.now(UTC) - last).total_seconds() / 3600
        return {
            "last_success_at": last.strftime("%Y-%m-%d %H:%M:%S"),
            "hours_since": round(hours, 1),
            "stale": hours > 24,
        }

    async def auto_fill_cat_prefixes(self) -> dict[str, Any]:
        """按叶子类目下存量主商家编码自动推断并回填 code_prefix（商品A17 改自动）。

        只填空，不覆盖管理员手工值；跳过补链推断节点、无商品类目与多前缀冲突类目。
        同步成功后自动调用；新增时若所选类目仍为空也会现算一次（懒兜底）。
        """
        cats = list(
            (
                await self.db.scalars(
                    select(SellerCatModel).where(SellerCatModel.is_deleted.is_(False))
                )
            ).all()
        )
        parents = {c.parent_cid for c in cats}
        leaves = [c for c in cats if c.cid not in parents]
        stats = {"filled": 0, "conflict": 0, "no_items": 0}
        if not leaves:
            return stats
        links = (
            await self.db.execute(
                select(ItemSellerCatModel.seller_cat_cid, ItemModel.outer_id)
                .join(ItemModel, ItemModel.id == ItemSellerCatModel.item_id)
                .where(ItemSellerCatModel.seller_cat_cid.in_([c.cid for c in leaves]))
            )
        ).all()
        by_cat: dict[int, list[str]] = defaultdict(list)
        for cid, code in links:
            by_cat[cid].append(str(code))
        for cat in leaves:
            if cat.code_prefix or cat.is_inferred:
                continue
            codes = by_cat.get(cat.cid, [])
            if not codes:
                stats["no_items"] += 1
                continue
            prefix = infer_code_prefix(codes)
            if prefix is None or len(prefix) > 32:
                stats["conflict"] += 1
                continue
            cat.code_prefix = prefix
            stats["filled"] += 1
        if stats["filled"]:
            await self.db.flush()
        return stats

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

    async def set_cat_prefix(self, cid: int, code_prefix: str) -> dict[str, Any]:
        """管理员手工给末级类目配编码前缀（商品A16／A17）：父级拒绝，不做批量回填。"""
        cat = await self.db.scalar(
            select(SellerCatModel).where(
                SellerCatModel.cid == cid, SellerCatModel.is_deleted.is_(False)
            )
        )
        if cat is None:
            raise CustomException(msg="该类目不存在，请先同步该根类目")
        child_count = int(
            await self.db.scalar(
                select(func.count()).select_from(SellerCatModel).where(
                    SellerCatModel.parent_cid == cid, SellerCatModel.is_deleted.is_(False)
                )
            )
            or 0
        )
        if child_count:
            raise CustomException(msg="只能给末级类目配置编码前缀，请先选择末级节点")
        if cat.is_inferred:
            raise CustomException(msg="该类目是 fullName 补链的推断节点，cid 非快麦真实值，不能配置编码前缀")
        prefix = code_prefix.strip()
        if any(ch.isspace() for ch in prefix):
            raise CustomException(msg="编码前缀不能包含空白字符")
        if len(prefix) > 32:
            raise CustomException(msg="编码前缀最长 32 个字符")
        cat.code_prefix = prefix
        await self.db.flush()
        return {"cid": cid, "code_prefix": prefix}

    async def _next_outer_id(self, prefix: str) -> str:
        """序号取本地 epc_item 副本里该前缀已用最大值 +1（官方无按前缀查序号的接口）。"""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        codes = list(
            (
                await self.db.scalars(
                    select(ItemModel.outer_id).where(
                        ItemModel.outer_id.like(f"{escaped}%", escape="\\"),
                        ItemModel.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        return next_outer_id(prefix, codes)

    async def _cat_path(self, cat: SellerCatModel) -> tuple[list[str], int | None]:
        """从末级类目沿 parent_cid 上溯出完整路径名，与同步落库的 fullName 原文格式一致。"""
        names: list[str] = []
        current: SellerCatModel | None = cat
        visited: set[int] = set()
        while current is not None and current.cid not in visited:
            visited.add(current.cid)
            names.append(current.name)
            if not current.parent_cid:
                break
            current = await self.db.scalar(
                select(SellerCatModel).where(
                    SellerCatModel.cid == current.parent_cid,
                    SellerCatModel.is_deleted.is_(False),
                )
            )
        names.reverse()
        return names, cat.root_cid

    async def create(self, data: ItemCreateSchema) -> dict[str, Any]:
        """新增商品：生成编码 → 判存 → 先调快麦拿 id → 再落库（决策 12，与编辑落库顺序相反）。"""
        cat = await self.db.scalar(
            select(SellerCatModel).where(
                SellerCatModel.cid == data.seller_cat_cid,
                SellerCatModel.is_deleted.is_(False),
            )
        )
        if cat is None:
            raise CustomException(msg="所选末级类目不存在，请先同步该根类目")
        child_count = int(
            await self.db.scalar(
                select(func.count()).select_from(SellerCatModel).where(
                    SellerCatModel.parent_cid == data.seller_cat_cid,
                    SellerCatModel.is_deleted.is_(False),
                )
            )
            or 0
        )
        if child_count:
            raise CustomException(msg="新增商品只能选末级类目，请勿选择父类目")
        if cat.is_inferred:
            raise CustomException(msg="该类目是 fullName 补链的推断节点，cid 非快麦真实值，不能用于新增写回")
        prefix = (cat.code_prefix or "").strip()
        if not prefix:
            # 商品A17 懒兜底：即使没跑过同步后的批量回填，也按该类目存量编码现算一次。
            await self.auto_fill_cat_prefixes()
            prefix = (cat.code_prefix or "").strip()
        if not prefix:
            raise CustomException(
                msg="该末级类目下没有可参照的存量商品编码，无法自动推断前缀，请在左侧类目树上手工设置"
            )

        title = data.title.strip()
        if not title:
            raise CustomException(msg="商品名称不能为空")
        outer_id = await self._next_outer_id(prefix)
        if len(outer_id) > 64:
            raise CustomException(msg="生成的主商家编码超过 64 字符，请先缩短该类目前缀")

        skus: list[dict[str, Any]] = []
        for ordinal, row in enumerate(data.skus, start=1):
            properties_name = row.properties_name.strip()
            if not properties_name:
                raise CustomException(msg="规格名不能为空")
            skus.append({
                "sku_outer_id": sku_outer_id(outer_id, ordinal),
                "properties_name": properties_name,
                "purchase_price": row.purchase_price,
                "weight": row.weight,
                "sku_pic_path": row.sku_pic_path,
            })
        cat_path, root_cid = await self._cat_path(cat)
        item = await publish_new_item(
            self.auth, self.db, self.redis,
            cat=cat, cat_path=cat_path, root_cid=root_cid,
            outer_id=outer_id, title=title,
            purchase_price=data.purchase_price,
            weight=data.weight, period_cast=data.period_cast,
            pic_path=data.pic_path,
            skus=skus,
        )
        # 不套 ItemOutSchema：新建 ORM 对象的 created_by / updated_by 是懒加载关系，
        # model_validate 会触发 MissingGreenlet（端到端测试实测 400），这里只回列字段。
        return {
            "id": item.id,
            "sys_item_id": item.sys_item_id,
            "outer_id": item.outer_id,
            "title": item.title,
            "sku_outer_ids": [row["sku_outer_id"] for row in skus],
        }

    async def seller_cat_count(self) -> int:
        return int(
            await self.db.scalar(
                select(func.count()).select_from(SellerCatModel).where(SellerCatModel.is_deleted.is_(False))
            )
            or 0
        )
