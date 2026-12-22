"""手动同步引擎：快麦全量拉取 → 分类树补链 → 按根过滤 → 单事务重建本地从属副本。

不新增任何调度、定时器或重试；一次按钮 = 一次快照 = 一次重建（ADR-0046、设计文档第五节）。
失败时抛异常让请求级事务整批回滚，不留半套数据或悬挂 running 批次。
"""

import asyncio
import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_product.mapping.mirror import release_deleted_item_links
from app.plugin.module_product.mapping.model import MirrorModel, SourceModel

from .category_links import category_paths, deepest_paths
from .kuaimai_writeback import read_sku_image
from .model import (
    ClassifyDictModel,
    ItemModel,
    ItemSellerCatModel,
    ItemSkuModel,
    SellerCatModel,
    SyncBatchModel,
)

_PAGE_SIZE = 200  # 快麦单页硬上限，超过报参数错误
_MAX_PAGES = 10  # 保护闸：本期账套 581 条 = 3 页，翻倍留余量，超了宁可失败不静默截断

# 同根同步并发闸：进程内锁即可（手动按钮低频、单进程后端）；跨 worker 场景
# 由 SyncBatchModel 的 running 记录做审计，不做分布式锁（本期无调度、无多 worker 同步）。
_SYNC_LOCKS: dict[int, asyncio.Lock] = {}


def _lock_for(root_cid: int) -> asyncio.Lock:
    lock = _SYNC_LOCKS.get(root_cid)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[root_cid] = lock
    return lock


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


async def fetch_live_root_cats(redis: Redis) -> list[dict[str, Any]]:
    """快麦实时一级根类目：供同步下拉使用，不写库、不读本地副本。"""
    cats = await KuaimaiClient(redis).get_seller_cats()
    roots: list[dict[str, Any]] = []
    for row in cats:
        if not isinstance(row, dict) or row.get("parentCid") is None:
            continue
        cid = _to_int(row.get("cid"))
        # 只允许 parentCid=0 的真根；cid=0 是占位行，cid=-1 是快麦内置「未分类」根，必须保留。
        if cid == 0 or _to_int(row.get("parentCid")) != 0:
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        child_count = sum(
            1 for child in cats
            if isinstance(child, dict) and _to_int(child.get("parentCid")) == cid
        )
        roots.append({"cid": cid, "name": name, "child_count": child_count})
    return sorted(roots, key=lambda item: (item["name"], item["cid"]))


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_ts(value: Any) -> int | None:
    """快麦 created/modified 既可能是时间戳也可能是日期串，统一成秒级整数。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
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


def _json_load(value: Any, default: Any = None) -> Any:
    if isinstance(value, (list, dict)):
        return value
    if not isinstance(value, str) or not value.strip():
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def _fullname_paths(item: dict[str, Any]) -> list[list[str]]:
    """sellerCats[].fullName 实测是 JSON 字符串（如 '["未分类"]'），先 loads 再过滤。"""
    rows = item.get("sellerCats") or []
    if not isinstance(rows, list):
        return []
    paths: list[list[str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        names = _json_load(row.get("fullName"))
        if isinstance(names, list):
            cleaned = [str(x).strip() for x in names if str(x).strip()]
            if cleaned:
                paths.append(cleaned)
        elif isinstance(row.get("fullName"), str) and str(row["fullName"]).strip():
            paths.append([str(row["fullName"]).strip()])
    return paths


def _inferred_cid(path_key: str) -> int:
    """补链节点的伪 cid：用负数，保证永远不与快麦真实 cid 撞唯一键。"""
    return -int(hashlib.md5(path_key.encode("utf-8")).hexdigest()[:12], 16)


def _real_ancestor_path(cid: int, by_cid: dict[int, dict[str, Any]]) -> list[str]:
    """真实节点沿 parentCid 上溯到根；父级不在返回集（57 个孤儿）时返回从孤儿起的名字链。"""
    path: list[str] = []
    seen: set[int] = set()
    current = by_cid.get(cid)
    while current and cid not in seen:
        seen.add(cid)
        path.append(str(current.get("name") or ""))
        parent = _to_int(current.get("parentCid"))
        if parent == 0:
            break
        cid = parent
        current = by_cid.get(cid)
    return list(reversed(path))


def _build_cat_nodes(
    cats: list[dict[str, Any]], items: list[dict[str, Any]], root: dict[str, Any]
) -> list[dict[str, Any]]:
    """建本次根的子树：真实节点先入，再用商品 fullName 补 57 个孤儿父链。"""
    root_cid = _to_int(root.get("cid"))
    root_name = str(root.get("name") or "")

    by_cid = {_to_int(c.get("cid")): c for c in cats if isinstance(c, dict)}
    by_parent_name: dict[tuple[int, str], dict[str, Any]] = {}
    # 快麦同一父节点下的兄弟顺序 = 它们在返回数组里的下标；用于渲染时还原快麦界面顺序。
    sort_by_cid: dict[int, int] = {}
    for index, c in enumerate(cats):
        if isinstance(c, dict):
            by_parent_name.setdefault((_to_int(c.get("parentCid")), str(c.get("name") or "")), c)
            sort_by_cid.setdefault(_to_int(c.get("cid")), index)

    nodes: dict[int, dict[str, Any]] = {}

    def ensure(
        cid: int, parent_cid: int, name: str, level: int, full_path: str,
        inferred: bool, raw: dict[str, Any] | None = None, sort_order: int | None = None,
    ) -> dict[str, Any]:
        if cid in nodes:
            return nodes[cid]
        raw = raw or {}
        # 真实节点取快麦返回下标；补链节点没有下标，排在同层真实节点之后。
        if sort_order is None:
            sort_order = sort_by_cid.get(cid, 1000000 + cid % 100000)
        node = {
            "cid": cid,
            "parent_cid": parent_cid,
            "name": name,
            "level": level,
            "full_name_path": full_path,
            "sort_order": sort_order,
            "root_cid": root_cid,
            "source": "fullname_backfill" if inferred else "api",
            "is_inferred": inferred,
            "km_created": _to_ts(raw.get("created")),
            "km_modified": _to_ts(raw.get("modified")),
        }
        nodes[cid] = node
        return node

    ensure(root_cid, _to_int(root.get("parentCid")), root_name, 1, root_name, False, root)

    # ① 真实节点：能沿 parentCid 上溯到本根的整条链都落库
    for c in cats:
        if not isinstance(c, dict):
            continue
        path = _real_ancestor_path(_to_int(c.get("cid")), by_cid)
        if not path or path[0] != root_name:
            continue
        parent_cid = root_cid
        for i, name in enumerate(path):
            if i == 0:
                ensure(root_cid, _to_int(root.get("parentCid")), root_name, 1, root_name, False, root)
                parent_cid = root_cid
                continue
            key = (parent_cid, name)
            real = by_parent_name.get(key)
            cid = _to_int(real.get("cid")) if real else _inferred_cid("/".join(path[: i + 1]))
            ensure(cid, parent_cid, name, i + 1, "/".join(path[: i + 1]), real is None, real)
            parent_cid = cid

    # ② 商品 fullName 补链：孤儿父节点靠这条补齐（标 is_inferred）
    for item in items:
        for names in _fullname_paths(item):
            if not names or names[0] != root_name:
                continue
            parent_cid = root_cid
            for i, name in enumerate(names):
                if i == 0:
                    parent_cid = root_cid
                    continue
                key = (parent_cid, name)
                real = by_parent_name.get(key)
                if real is not None:
                    cid = _to_int(real.get("cid"))
                    ensure(cid, parent_cid, name, i + 1, "/".join(names[: i + 1]), False, real)
                else:
                    cid = _inferred_cid("/".join(names[: i + 1]))
                    ensure(cid, parent_cid, name, i + 1, "/".join(names[: i + 1]), True)
                parent_cid = cid

    return list(nodes.values())


async def _fetch_all_items(client: KuaimaiClient) -> list[dict[str, Any]]:
    """全量分页拉商品；任一页失败整次失败，不返回半套快照。"""
    collected: list[dict[str, Any]] = []
    total: int | None = None
    for page in range(1, _MAX_PAGES + 1):
        resp = await client.list_items(page_no=page, page_size=_PAGE_SIZE)
        rows = resp.get("items") or []
        if not isinstance(rows, list):
            raise CustomException(msg="快麦商品列表返回格式异常")
        collected.extend(rows)
        if total is None:
            total = _to_int(resp.get("total"), 0)
            if total > _MAX_PAGES * _PAGE_SIZE:
                raise CustomException(
                    msg=f"快麦商品总数 {total} 超出本期同步上限 {_MAX_PAGES * _PAGE_SIZE}，请先收窄账套"
                )
        if not rows or len(collected) >= total:
            return collected
    raise CustomException(msg="快麦商品分页未能在上限内拉完，本次同步放弃（旧副本保持不变）")


def _sku_fields(raw: Any, main_pic: str | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    props = raw.get("propertiesName")
    if isinstance(props, list):
        props = ";".join(str(p) for p in props)
    outer = str(raw.get("skuOuterId") or "")
    if not outer:
        return None
    return {
        "sys_sku_id": _to_int(raw.get("sysSkuId"), 0) or None,
        "sku_outer_id": outer,
        "properties_name": str(props or "")[:256],
        "sku_pic_path": read_sku_image(raw, main_pic),
        "price_output": _to_float(raw.get("priceOutput")),
        "purchase_price": _to_float(raw.get("purchasePrice")),
        "weight": _to_float(raw.get("weight")),
        "active_status": _to_int(raw.get("activeStatus"), 1),
    }


async def _sync_source_sku_codes(
    db: AsyncSession, current_codes: dict[int, dict[int, str]], previous_ids: dict[int, dict[str, int]],
) -> None:
    if not current_codes:
        return
    sources = (await db.scalars(select(SourceModel).where(SourceModel.sys_item_id.in_(list(current_codes))))).all()
    mirror_ids = {
        str(link["mapping_id"]) for source in sources for link in source.sku_links
        if not _to_int(link.get("sys_sku_id")) and link.get("mapping_id")
    }
    mirrors = {}
    if mirror_ids:
        mirrors = {row.id: row for row in (
            await db.scalars(select(MirrorModel).where(MirrorModel.id.in_(mirror_ids)))
        ).all()}
    for source in sources:
        updated = []
        for link in source.sku_links:
            sku_id = _to_int(link.get("sys_sku_id"))
            if not sku_id:
                mirror = mirrors.get(str(link.get("mapping_id") or ""))
                if mirror is not None:
                    if mirror.product_id == source.product_id and _to_int(mirror.sys_item_id) == source.sys_item_id:
                        sku_id = _to_int(mirror.payload.get("sysSkuId"))
                else:
                    sku_id = previous_ids.get(source.sys_item_id, {}).get(link.get("sku_outer_id"), 0)
            new_code = current_codes[source.sys_item_id].get(sku_id)
            updated.append({**link, "sku_outer_id": new_code, "sys_sku_id": str(sku_id)} if new_code else link)
        if updated != source.sku_links:
            source.sku_links = updated


async def _rebuild(
    auth: AuthSchema,
    db: AsyncSession,
    redis: Redis,
    root_cid: int,
) -> dict[str, Any]:
    # 同步前硬闸：有待提交/已提交记录时拒绝，避免重建覆盖未推送的编辑
    pending = await db.scalar(
        select(func.count()).select_from(ItemModel).where(
            ItemModel.pub_state.in_(["pending", "committed"]),
            ItemModel.is_deleted.is_(False),
        )
    )
    if pending:
        raise CustomException(msg=f"本地有 {pending} 条商品处于待提交/已提交状态，请先完成写回再同步")

    client = KuaimaiClient(redis)
    cats = await client.get_seller_cats()
    classifies = await client.get_classifies()
    items = await _fetch_all_items(client)

    root = next(
        (c for c in cats if isinstance(c, dict) and _to_int(c.get("cid")) == root_cid
         and _to_int(c.get("parentCid")) == 0),
        None,
    )
    if root is None:
        raise CustomException(msg=f"快麦商品分类树中没有该一级根(cid={root_cid})")
    root_name = str(root.get("name") or "")

    nodes = _build_cat_nodes(cats, items, root)
    uid = auth.user.id or None
    batch_id = str(uuid.uuid4())
    batch = SyncBatchModel(
        batch_id=batch_id, root_cid=root_cid, root_name=root_name,
        status="running", trigger="manual_button",
        created_id=uid, updated_id=uid,
    )
    db.add(batch)
    await db.flush()

    node_by_cid = {n["cid"]: n for n in nodes}

    # ---- 类目：按 cid 增量 upsert，不删表（商品A48） ----
    existing_cats = {
        c.cid: c
        for c in (
            await db.scalars(
                select(SellerCatModel).where(SellerCatModel.cid.in_(list(node_by_cid)))
            )
        ).all()
    }
    for cid, node in node_by_cid.items():
        cat = existing_cats.get(cid)
        if cat is None:
            db.add(SellerCatModel(
                cid=cid, parent_cid=node["parent_cid"], name=node["name"],
                level=node["level"], full_name_path=node["full_name_path"],
                sort_order=node["sort_order"], code_prefix="",
                root_cid=node["root_cid"], source=node["source"], is_inferred=node["is_inferred"],
                km_created=node["km_created"], km_modified=node["km_modified"],
                created_id=uid, updated_id=uid,
            ))
            continue
        # 已存在：只更新快麦回传字段，管理员的 code_prefix 不在覆盖列表里，天然保留
        cat.parent_cid = node["parent_cid"]
        cat.name = node["name"]
        cat.level = node["level"]
        cat.full_name_path = node["full_name_path"]
        cat.sort_order = node["sort_order"]
        cat.root_cid = node["root_cid"]
        cat.source = node["source"]
        cat.is_inferred = node["is_inferred"]
        cat.km_created = node["km_created"]
        cat.km_modified = node["km_modified"]
        cat.updated_id = uid

    # 本次根范围内、快麦已经没有的类目物理删（含补链推断节点）；其他根不动
    stale_cids = [
        c.cid
        for c in (
            await db.scalars(
                select(SellerCatModel).where(SellerCatModel.root_cid == root_cid)
            )
        ).all()
        if c.cid not in node_by_cid
    ]
    if stale_cids:
        await db.execute(delete(SellerCatModel).where(SellerCatModel.cid.in_(stale_cids)))
    await db.flush()

    # 辅助字典单独 upsert，不随同步删除
    existing_kmids = set((await db.scalars(select(ClassifyDictModel.km_id))).all())
    for c in classifies:
        if not isinstance(c, dict):
            continue
        km_id = _to_int(c.get("id"))
        if not km_id:
            continue
        if km_id in existing_kmids:
            continue
        db.add(ClassifyDictModel(
            km_id=km_id, name=str(c.get("name") or ""),
            parent_id=_to_int(c.get("parentId"), -1),
            km_created=_to_ts(c.get("created")), km_modified=_to_ts(c.get("modified")),
            created_id=uid, updated_id=uid,
        ))

    # 快麦商品快照是全量的。已有跨根商品即使移出当前根，也要保留其他有效归属。
    paths_by_id = await category_paths(db)
    cid_by_path = {path: cid for cid, path in paths_by_id.items()}
    if len(cid_by_path) != len(paths_by_id):
        raise CustomException(msg="分类完整路径不唯一，请核对分类树")
    root_members = set(await db.scalars(
        select(ItemModel.sys_item_id).outerjoin(ItemSellerCatModel, ItemSellerCatModel.item_id == ItemModel.id)
        .where(or_(ItemModel.root_cid == root_cid,
                   ItemSellerCatModel.seller_cat_cid.in_([*node_by_cid, *stale_cids])))
    ))

    # ---- 商品：优先按快麦系统主商品 ID 更新，兼容商家编码变更 ----
    incoming: list[tuple[dict[str, Any], str, int, list[list[str]]]] = []
    incoming_by_id: dict[int, str] = {}
    incoming_by_code: dict[str, int] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        outer_id = str(raw.get("outerId") or "")
        sys_item_id = _to_int(raw.get("sysItemId"))
        if not outer_id or not sys_item_id:
            continue  # 无商家编码/无系统ID的行无法做写回定位，按脏数据跳过
        paths = _fullname_paths(raw)
        if not any(p[0] == root_name for p in paths) and sys_item_id not in root_members:
            continue
        if not paths:
            raise CustomException(msg="已有商品缺少分类路径，请核对快麦分类后再同步")
        if sys_item_id in incoming_by_id or outer_id in incoming_by_code:
            if incoming_by_id.get(sys_item_id) == outer_id and incoming_by_code.get(outer_id) == sys_item_id:
                continue  # 分页重复返回同一商品
            raise CustomException(msg=f"快麦返回互相冲突的商品 ID 和商家编码，请核对 {outer_id}（{sys_item_id}）")
        incoming_by_id[sys_item_id] = outer_id
        incoming_by_code[outer_id] = sys_item_id
        incoming.append((raw, outer_id, sys_item_id, paths))

    # 同时查跨根历史记录，避免商品改码和移动类目时插入相同系统 ID。
    existing_items = (await db.scalars(select(ItemModel).where(or_(
        ItemModel.sys_item_id.in_(root_members),
        ItemModel.sys_item_id.in_(list(incoming_by_id)),
        ItemModel.outer_id.in_(list(incoming_by_code)),
    )))).all()
    existing_by_id = {row.sys_item_id: row for row in existing_items}
    existing_by_code = {row.outer_id: row for row in existing_items}
    matched_ids: set[int] = set()
    renamed_codes: dict[int, str] = {}
    code_bindings = []

    entries: list[tuple[ItemModel, set[int], dict[str, Any]]] = []
    for raw, outer_id, sys_item_id, paths in incoming:
        item = existing_by_id.get(sys_item_id)
        code_owner = existing_by_code.get(outer_id)
        if code_owner is not None and code_owner is not item:
            if item is not None or code_owner.sys_item_id in incoming_by_id:
                raise CustomException(msg=f"商家编码 {outer_id} 已占用，请核对快麦商品 ID {sys_item_id}")
            item = code_owner
        if item is not None:
            matched_ids.add(item.id)
        if item is not None and item.pub_state in ("pending", "committed"):
            continue  # 正在写回快麦，本地是唯一真相：整行跳过，连 SKU／路径都不碰

        if item is not None:
            code_bindings.append((item.outer_id, item.sys_item_id, None))
        code_bindings.append((outer_id, sys_item_id, None))

        extend = _json_load(raw.get("extendPics"))
        if isinstance(extend, str):
            extend = [x.strip() for x in extend.split(",") if x.strip()]
        if not isinstance(extend, list):
            extend = None

        # 首次只同步一个根时，尚未下载的另一个根保留在原始快照，等该根同步再关联。
        targets = deepest_paths(paths)
        resolved = {path: cid_by_path[path] for path in targets if path in cid_by_path}
        if not resolved or any(p[0] == root_name and p not in resolved for p in targets):
            raise CustomException(msg="无法确定商品所属分类，请先同步目标分类根")
        roots = {cid_by_path[p[:1]] for p in resolved}
        owner = item.root_cid if item and item.root_cid in roots else min(roots)
        values: dict[str, Any] = {
            "sys_item_id": sys_item_id,
            "outer_id": outer_id,
            "title": str(raw.get("title") or ""),
            "pic_path": raw.get("picPath"),
            "extend_pics": extend,
            "price_output": _to_float(raw.get("priceOutput")),
            "purchase_price": _to_float(raw.get("purchasePrice")),
            "weight": _to_float(raw.get("weight")),
            # 快麦读接口不回显 periodCast：不写这一列，本地手工值自然保留
            "item_request_type": _to_int(raw.get("itemRequestType"), 0) or None,
            "active_status": _to_int(raw.get("activeStatus"), 1),
            "cat_id": _to_int(raw.get("catId"), 0) or None,
            "classify_snapshot": _json_load(raw.get("classify")),
            "seller_cats_snapshot": raw.get("sellerCats") if isinstance(raw.get("sellerCats"), list) else None,
            "root_cid": owner,
            "sync_batch_id": batch_id,
            "km_created": _to_ts(raw.get("created")),
            "km_modified": _to_ts(raw.get("modified")),
            "status": 0,
            "is_deleted": False,
        }
        if item is None:
            item = ItemModel(
                pub_state="idle", archive_origin="kuaimai",
                created_id=uid, updated_id=uid, **values,
            )
            db.add(item)
        else:
            if item.sys_item_id == sys_item_id and item.outer_id != outer_id:
                renamed_codes[sys_item_id] = outer_id
            for key, value in values.items():
                setattr(item, key, value)
            item.updated_id = uid
            item.pub_state = "idle"  # 同步一次＝解锁一次编辑（商品A52）
        entries.append((item, set(resolved.values()), raw))

    await db.flush()  # 批量拿新建商品的自增 id，避免逐条 flush
    for sys_item_id, outer_id in renamed_codes.items():
        await db.execute(update(SourceModel).where(SourceModel.sys_item_id == sys_item_id).values(outer_id=outer_id))

    touched_ids = [item.id for item, _, _ in entries]
    existing_skus: dict[int, list[ItemSkuModel]] = {}
    existing_links: dict[int, dict[int, int]] = {}
    if touched_ids:
        for row in (
            await db.scalars(
                select(ItemSkuModel).where(ItemSkuModel.item_id.in_(touched_ids))
            )
        ).all():
            existing_skus.setdefault(row.item_id, []).append(row)
        for row in (
            await db.scalars(
                select(ItemSellerCatModel).where(ItemSellerCatModel.item_id.in_(touched_ids))
            )
        ).all():
            existing_links.setdefault(row.item_id, {})[row.seller_cat_cid] = row.id

    stale_sku_ids: list[int] = []
    stale_path_ids: list[int] = []
    current_sku_codes: dict[int, dict[int, str]] = {}
    previous_sku_ids: dict[int, dict[str, int]] = {}
    for item, cids, raw in entries:
        previous = existing_links.get(item.id, {})
        for cid in sorted(cids - previous.keys()):
            db.add(ItemSellerCatModel(item_id=item.id, seller_cat_cid=cid))
        stale_path_ids.extend(previous[cid] for cid in previous.keys() - cids)

        # 商品内优先按快麦规格 ID 匹配，商家编码可变。
        old_skus = existing_skus.get(item.id, [])
        by_sku_id = {row.sys_sku_id: row for row in old_skus if row.sys_sku_id}
        by_sku_code = {row.sku_outer_id: row for row in old_skus}
        previous_sku_ids[item.sys_item_id] = {row.sku_outer_id: sku_id for sku_id, row in by_sku_id.items()}
        sku_codes: dict[int, str] = {}
        matched_sku_ids: set[int] = set()
        keep_skus: set[str] = set()
        for ordinal, raw_sku in enumerate(raw.get("skus") or []):
            fields = _sku_fields(raw_sku, raw.get("picPath"))
            if fields is None:
                continue
            code = fields["sku_outer_id"]
            if code in keep_skus:
                continue  # 快麦返回重复编码时只取第一条，避免撞唯一键
            keep_skus.add(code)
            sku_id = fields["sys_sku_id"]
            row = by_sku_id.get(sku_id)
            code_owner = by_sku_code.get(code)
            if row is not None and code_owner is not None and row is not code_owner:
                raise CustomException(msg=f"规格商家编码 {code} 已被另一规格使用，请核对快麦规格 ID {sku_id}")
            row = row or code_owner
            if sku_id is None and row is not None:
                fields["sys_sku_id"] = sku_id = row.sys_sku_id
            if sku_id:
                if sku_id in sku_codes:
                    raise CustomException(msg=f"快麦规格 ID {sku_id} 对应多个商家编码，请核对 {item.outer_id}")
                sku_codes[sku_id] = code
                if row is not None and row.sys_sku_id:
                    code_bindings.append((row.sku_outer_id, item.sys_item_id, row.sys_sku_id))
                code_bindings.append((code, item.sys_item_id, sku_id))
            if row is None:
                db.add(ItemSkuModel(item_id=item.id, ordinal=ordinal, **fields))
            else:
                if row.id in matched_sku_ids:
                    raise CustomException(msg=f"商品 {item.outer_id} 的规格 {code} 与另一个编码指向同一档案")
                matched_sku_ids.add(row.id)
                if (fields["sku_pic_path"] is None and raw.get("picPath")
                        and raw.get("picPath") in (raw_sku.get("skuPicPath"), raw_sku.get("picPath"))
                        and row.sku_pic_path != raw.get("picPath")):
                    fields["sku_pic_path"] = row.sku_pic_path
                for key, value in fields.items():
                    setattr(row, key, value)
                row.ordinal = ordinal
        stale_sku_ids.extend(row.id for row in old_skus if row.id not in matched_sku_ids)
        if sku_codes:
            current_sku_codes[item.sys_item_id] = sku_codes

    await _sync_source_sku_codes(db, current_sku_codes, previous_sku_ids)
    if entries:
        from .code_ownership import register_kuaimai_codes
        from ..library.identity import detect_archive_drift

        await register_kuaimai_codes(db, code_bindings)
        await detect_archive_drift(db, {item.sys_item_id: item.outer_id for item, _, _ in entries},
                                   current_sku_codes)
    if stale_sku_ids:
        await db.execute(delete(ItemSkuModel).where(ItemSkuModel.id.in_(stale_sku_ids)))
    if stale_path_ids:
        await db.execute(delete(ItemSellerCatModel).where(ItemSellerCatModel.id.in_(stale_path_ids)))

    # 本次根范围内、快麦已经没有的商品物理删（写回中的跳过；子表一并删，不依赖 DB 外键）
    stale_items = [
        row for row in existing_items
        if row.sys_item_id in root_members and row.id not in matched_ids and row.pub_state not in ("pending", "committed")
    ]
    mapping_release_ok = True
    if stale_items:
        stale_item_ids = [row.id for row in stale_items]
        stale_sys_ids = [row.sys_item_id for row in stale_items]
        mapping_release_ok = await release_deleted_item_links(redis, db, client, stale_sys_ids)
        await db.execute(delete(SourceModel).where(SourceModel.sys_item_id.in_(stale_sys_ids)))
        await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id.in_(stale_item_ids)))
        await db.execute(delete(ItemSellerCatModel).where(ItemSellerCatModel.item_id.in_(stale_item_ids)))
        await db.execute(delete(ItemModel).where(ItemModel.id.in_(stale_item_ids)))

    item_count = len(entries)
    batch.status = "success"
    batch.item_count = item_count
    batch.cat_count = len(nodes)
    await db.flush()
    return {
        "batch_id": batch_id, "root_cid": root_cid, "root_name": root_name,
        "status": "success", "item_count": item_count, "cat_count": len(nodes),
        "message": None if mapping_release_ok else "商品已同步，旧 1688 映射解绑待确认，请到映射管理核对",
    }


async def manual_sync(auth: AuthSchema, db: AsyncSession, redis: Redis, root_cid: int) -> dict[str, Any]:
    """手动按根同步入口；同根并发直接拒绝，不让两次重建互相覆盖。"""
    lock = _lock_for(root_cid)
    if lock.locked():
        raise CustomException(msg="该根类目正在同步中，请等待本次完成后重试")
    async with lock:
        return await _rebuild(auth, db, redis, root_cid)
