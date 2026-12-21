"""商品档案服务层：查询编排 + 同步／写回调用（新增按 ADR-0046 决策 7／12 实现）。"""

import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import httpx
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema, PageResultSchema
from app.core.exceptions import CustomException
from app.plugin.module_product.timing import timed
from app.utils.common_util import search_to_dict

from .category_links import category_paths
from .crud import ItemCRUD
from .kuaimai_sync import fetch_live_root_cats, manual_sync
from .kuaimai_writeback import (
    infer_code_prefix,
    next_outer_id,
    publish_new_item,
    sku_outer_id,
    writeback,
)
from .local_delivery import LocalDeliveryService as LocalDeliveryService
from .local_delivery import sku_key
from .model import ItemModel, ItemSellerCatModel, ItemSkuModel, SellerCatModel, SkuDeliveryModel, SyncBatchModel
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
        item_by_id = {item.id: item for item in items}
        all_skus = list((await self.db.scalars(
            select(ItemSkuModel).where(ItemSkuModel.item_id.in_(ids)).order_by(ItemSkuModel.ordinal)
        )).all())
        keys = [sku_key(item_by_id[sku.item_id], sku) for sku in all_skus]
        settings = {row.sku_key: row.delivery_mode for row in (await self.db.scalars(
            select(SkuDeliveryModel).where(SkuDeliveryModel.sku_key.in_(keys))
        )).all()} if keys else {}
        sku_map: dict[int, list[ItemSkuOutSchema]] = defaultdict(list)
        for sku in all_skus:
            output = ItemSkuOutSchema.model_validate(sku)
            output.delivery_mode = settings.get(sku_key(item_by_id[sku.item_id], sku), "unset")
            sku_map[sku.item_id].append(output)
        path_map: dict[int, list[str]] = defaultdict(list)
        links = (await self.db.execute(
            select(ItemSellerCatModel.item_id, ItemSellerCatModel.seller_cat_cid)
            .where(ItemSellerCatModel.item_id.in_(ids)).order_by(ItemSellerCatModel.seller_cat_cid)
        )).all()
        paths = await category_paths(self.db) if links else {}
        for item_id, cid in links:
            if cid in paths:
                path_map[item_id].append(json.dumps(paths[cid], ensure_ascii=False))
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
                        select(ItemSellerCatModel.item_id).distinct().where(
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

    async def sync(self, root_cid: int) -> dict[str, Any]:
        try:
            result = await manual_sync(self.auth, self.db, self.redis, root_cid)
        except httpx.TimeoutException as exc:
            raise CustomException(msg="同步快麦超时，本次同步未完成，本地数据未更新，请稍后重试", status_code=504) from exc
        except httpx.TransportError as exc:
            raise CustomException(msg="连接快麦失败，本次同步未完成，本地数据未更新，请检查网络后重试", status_code=502) from exc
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
        patches: dict[str, Any] = data.model_dump(
            exclude_unset=True, exclude_none=True, exclude={"skus", "new_skus", "sku_sync_id"}
        )
        sku_patches: dict[int, dict[str, Any]] = {}
        for sku in data.skus or []:
            if sku.id in sku_patches:
                raise CustomException(msg="提交的规格重复，请刷新商品后重试")
            sku_patches[sku.id] = sku.model_dump(exclude_unset=True, exclude_none=True, exclude={"id"})
        additions = [sku.model_dump(exclude_none=True) for sku in data.new_skus]
        if additions and not data.sku_sync_id:
            raise CustomException(msg="新增规格缺少同步标识，请刷新商品后重试")
        return await writeback(
            self.auth, self.db, self.redis, id, patches=patches, sku_patches=sku_patches,
            additions=additions, sync_id=str(data.sku_sync_id) if data.sku_sync_id else None,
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
        """商品A68：本地已同步副本（含停用）最大值 +1，不填中间空号。"""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        from ..capture.pool_model import CodeOwner
        codes = list((await self.db.scalars(select(ItemModel.outer_id).where(
            ItemModel.outer_id.like(f"{escaped}%", escape="\\"), ItemModel.is_deleted.is_(False),
        ).union_all(select(CodeOwner.code).where(CodeOwner.code.startswith(prefix, autoescape=True))))).all())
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
        from app.core.database import async_db_session
        from app.plugin.module_product.mapping.mirror import write_lock
        # 取号到 ERP 创建及本地提交串行，避免不同来源同时通过精确判存后 upsert 同一编码。
        # 独立会话确保锁释放前已提交；不依赖请求结束时才提交的 db_getter。
        async with write_lock(self.redis, key="product:archive:create", expire=1800, message="其他商品正在发布，请稍后重试"):
            async with async_db_session() as source_db:
                try:
                    service = type(self)(self.auth, source_db, self.redis)
                    result = await service._create_source(data) if data.source_url else await service._create(data)
                    await source_db.commit()
                    return result
                except Exception:
                    await source_db.rollback()
                    raise

    @timed("capture.publish_total")
    async def _create_source(self, data: ItemCreateSchema) -> dict[str, Any]:
        from app.plugin.module_product.mapping.capture import auto_map, canonical, preflight
        from app.plugin.module_product.mapping.model import SourceModel
        pid, url = canonical(data.source_url)
        source_title = (data.source_title or "").strip() or None
        lock = f"product:source:create:{pid}"
        if not await self.redis.set(lock, "publishing", nx=True, ex=900):
            raise CustomException(msg="该来源正在发布，请稍后查询已有商品")
        try:
            if data._library_codes:
                from ..capture.pool_model import CapturedSku, CapturedProduct
                product = await self.db.scalar(select(CapturedProduct).where(
                    CapturedProduct.source_id == pid).with_for_update())
                if (not product or not product.is_active or product.is_deleted
                        or product.code != data._library_codes[0] or product.code_sync_status in ("pending", "failed")):
                    raise CustomException(msg="产品库资料已变化或尚未同步，请刷新后再试")
                sku_query = select(CapturedSku).where(CapturedSku.product_id == product.id)
                if not data._dropship_transfer:
                    sku_query = sku_query.where(CapturedSku.is_active.is_(True))
                indexed = {s.sku_code: s for s in await self.db.scalars(sku_query.with_for_update())}
                if not set(data._library_codes[1]) <= indexed.keys():
                    raise CustomException(msg="产品库规格已变化或停用")
                if data._dropship_transfer and (set(data._library_codes[1]) != indexed.keys() or any(
                    indexed[code].original_price is None
                    or float(indexed[code].original_price) != sku.purchase_price
                    for code, sku in zip(data._library_codes[1], data.skus, strict=True)
                )):
                    raise CustomException(msg="产品库完整规格或原始价格已变化，请重新核对")
                if data._dropship_transfer:
                    data._inactive_sku_codes = {code for code, sku in indexed.items() if not sku.is_active}
            checked = await preflight(self.auth, self.db, self.redis, url)
            if checked["state"] != "new":
                if data._library_codes and checked.get("source_id") and product.code_sync_status == "not_linked":
                    product.code_sync_status = "pending"
                if source_title and checked.get("source_id"):
                    source = await self.db.get(SourceModel, checked["source_id"])
                    if source is not None and not source.title:
                        source.title = source_title
                await self.db.commit()
                return {**checked, "mapping_state": checked["state"], "mapping_message": checked["message"]}
            result = await self._create(data)
            source = SourceModel(
                product_id=pid, source_url=url, sys_item_id=result["sys_item_id"], outer_id=result["outer_id"],
                title=source_title,
                sku_links=[{"sku_outer_id": code, "source_sku_id": row.source_sku_id,
                            "source_spec_name": row.source_spec_name} for code, row in zip(result["sku_outer_ids"], data.skus, strict=True)],
                mapping_state="pending" if data.auto_mapping else "disabled", mapping_message="",
            )
            if data._library_codes:
                for link in source.sku_links:
                    sku = indexed[link["sku_outer_id"]]
                    link.update(product_sku_id=sku.id, spec_id=sku.source_spec_id)
                product.code_sync_status = "synced"
            self.db.add(source)
            # ERP 已创建；来源先持久化，映射异常不能使本地记录跟着回滚。
            await self.db.commit()
            await self.db.refresh(source)
            if data.auto_mapping:
                try:
                    if data._dropship_transfer:
                        active_codes = {code for code, sku in indexed.items() if sku.is_active}
                        await auto_map(self.db, self.redis, source, self.auth.user.id, active_codes=active_codes)
                    else:
                        await auto_map(self.db, self.redis, source, self.auth.user.id)
                    source.mapping_state, source.mapping_message = "success", "映射已保存并核验"
                except CustomException as exc:
                    source.mapping_state = "failed"
                    source.mapping_message = f"商品已创建，映射未完成：{exc.msg}。请勿重新发布商品"[:512]
                except Exception:
                    source.mapping_state, source.mapping_message = "failed", "商品已创建，映射未完成，请到 1688 映射核对；不要重新发布商品"
            result.update(source_id=source.id, mapping_state=source.mapping_state, mapping_message=source.mapping_message)
            if data._dropship_transfer:
                result["sku_links"] = source.sku_links
            await self.db.commit()
            return result
        finally:
            await self.redis.delete(lock)

    @timed("capture.erp_create_and_local_save")
    async def _create(self, data: ItemCreateSchema) -> dict[str, Any]:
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
        if not prefix and not data._library_codes:
            # 商品A17 懒兜底：即使没跑过同步后的批量回填，也按该类目存量编码现算一次。
            await self.auto_fill_cat_prefixes()
            prefix = (cat.code_prefix or "").strip()
        if not prefix and not data._library_codes:
            raise CustomException(
                msg="该末级类目下没有可参照的存量商品编码，无法自动推断前缀，请在左侧类目树上手工设置"
            )

        title = data.title.strip()
        if not title:
            raise CustomException(msg="商品名称不能为空")
        outer_id = data._library_codes[0] if data._library_codes else await self._next_outer_id(prefix)
        if len(outer_id) > 64:
            raise CustomException(msg="生成的主商家编码超过 64 字符，请先缩短该类目前缀")

        skus: list[dict[str, Any]] = []
        for ordinal, row in enumerate(data.skus, start=1):
            properties_name = row.properties_name.strip()
            if not properties_name:
                raise CustomException(msg="规格名不能为空")
            code = data._library_codes[1][ordinal - 1] if data._library_codes else sku_outer_id(outer_id, ordinal)
            skus.append({
                "sku_outer_id": code,
                "active_status": int(code not in data._inactive_sku_codes),
                "properties_name": properties_name,
                "purchase_price": row.purchase_price,
                "weight": row.weight,
                "sku_pic_path": row.sku_pic_path,
            })
        if not data._library_codes:
            from ..capture.pool_model import CodeOwner
            if await self.db.scalar(select(CodeOwner.code).where(
                CodeOwner.code.in_([outer_id, *(s["sku_outer_id"] for s in skus)]))):
                raise CustomException(msg="商品或规格编码已由产品库保留")
        if any(len(s["sku_outer_id"]) > 64 for s in skus):
            raise CustomException(msg="快麦规格编码不能超过 64 字符")
        cat_path, root_cid = await self._cat_path(cat)
        item = await publish_new_item(
            self.auth, self.db, self.redis,
            cat=cat, cat_path=cat_path, root_cid=root_cid,
            outer_id=outer_id, title=title,
            purchase_price=data.purchase_price,
            weight=data.weight, period_cast=data.period_cast,
            pic_path=data.pic_path,
            skus=skus,
            exact_create=data._dropship_transfer,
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
