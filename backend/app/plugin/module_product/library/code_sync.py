"""独立于本地改码事务。每次执行先读快麦，回读确认后才解除采购暂停。"""

from sqlalchemy import select

from app.core.exceptions import CustomException
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient

from ..archive.kuaimai_sync import _sku_fields
from ..archive.kuaimai_writeback import _READBACK_ITEM_FIELDS, _build_payload, _sys_item_id, find_remote_item
from ..archive.model import ItemModel, ItemSkuModel
from ..capture.pool_model import CapturedProduct, CapturedSku, CodeOwner
from ..mapping.model import MirrorModel, SourceModel
from .identity import source_key


class SyncConflict(Exception):
    pass


def require(condition, message):
    if not condition:
        raise SyncConflict(message)


def remote_rows(remote, item):
    require(_sys_item_id(remote) == item.sys_item_id, "快麦商品 ID 不一致")
    rows = {}
    for raw in remote.get("skus") or []:
        fields = _sku_fields(raw)
        require(fields and fields["sys_sku_id"] and fields["sys_sku_id"] not in rows, "快麦规格 ID 缺失或重复")
        rows[fields["sys_sku_id"]] = fields
    require(rows, "无法核对快麦规格")
    return rows


async def _sync(db, p, client, bindings):
    sources = (await db.scalars(select(SourceModel).where(SourceModel.product_id == p.source_id).with_for_update())).all()
    require(len(sources) == 1, "来源关联缺失或存在多个快麦商品，请人工核对")
    source = sources[0]
    item = await db.scalar(select(ItemModel).where(ItemModel.sys_item_id == source.sys_item_id).with_for_update())
    require(item and item.pub_state not in ("committed", "pending", "failed"), "请先同步或完成快麦档案写回")
    require(not await db.scalar(select(SourceModel.id).where(SourceModel.sys_item_id == item.sys_item_id, SourceModel.id != source.id)), "多个货源共用该档案，请人工核对")
    skus = (await db.scalars(select(CapturedSku).where(CapturedSku.product_id == p.id))).all()
    by_id = {s.id: s for s in skus}
    by_source = {s.source_sku_id: s for s in skus if s.source_sku_id}
    local = (await db.scalars(select(ItemSkuModel).where(ItemSkuModel.item_id == item.id).with_for_update())).all()
    remote = await client.get_item(sys_item_id=item.sys_item_id, whether_return_purchase=1)
    current = remote_rows(remote, item)
    require(remote["outerId"] in (item.outer_id, source.outer_id, p.code), "快麦主编码已被其他操作修改")
    targets, local_by_id, links, renamed = {}, {}, [], {}
    aliases = {source.outer_id: None, item.outer_id: None}
    for link in source.sku_links or []:
        target = by_id.get(link.get("product_sku_id")) or by_source.get(source_key(link.get("source_sku_id")))
        require(target and source_key(link.get("source_sku_id")) in (None, target.source_sku_id), "缺少唯一的产品库规格关联")
        old = link["sku_outer_id"]
        saved_id = int(link.get("sys_sku_id") or 0)
        candidates = [s for s in local if (s.sys_sku_id == saved_id if saved_id else s.sku_outer_id == old)]
        require(len(candidates) == 1, "请先同步快麦规格档案")
        archive = candidates[0]
        remote_ids = [key for key, value in current.items() if value["sku_outer_id"] == old]
        key = saved_id or archive.sys_sku_id or (remote_ids[0] if len(remote_ids) == 1 else None)
        require(key in current and key not in targets and current[key]["sku_outer_id"] in (old, target.sku_code), "快麦规格标识或编码与原关联不一致")
        targets[key] = target.sku_code
        local_by_id[key] = archive
        require(old and old not in aliases, "快麦历史编码重复")
        aliases[old] = target.id
        renamed[old] = target.sku_code
        links.append({**link, "product_sku_id": target.id, "sys_sku_id": str(key), "sku_outer_id": target.sku_code})
    require(targets and len(set(targets.values())) == len(targets), "规格关联不唯一")
    for alias, sku_id in aliases.items():
        owner = await db.get(CodeOwner, ("library", alias))
        if owner is None:
            db.add(CodeOwner(owner_type="library", code=alias, product_id=p.id, sku_id=sku_id))
        else:
            require((owner.product_id, owner.sku_id) == (p.id, sku_id), "快麦旧码已属于其他商品或规格")
    await db.flush()
    expected = {key: targets.get(key, v["sku_outer_id"]) for key, v in current.items()}
    require(len(set(expected.values())) == len(expected), "目标规格编码已被占用")
    from ..archive.code_ownership import register_kuaimai_codes

    archive_codes = [(code, item.sys_item_id, None) for code in (item.outer_id, remote["outerId"], p.code)]
    archive_codes.extend(
        (code, item.sys_item_id, key)
        for key in targets for code in (local_by_id[key].sku_outer_id, current[key]["sku_outer_id"], targets[key])
    )
    await register_kuaimai_codes(db, archive_codes)
    # 远端可能成功而回读超时，保留写入前确认的稳定 ID，使下次只需凭 ID 核验。
    bindings.extend((local_by_id[k].id, k) for k in targets)
    if remote["outerId"] != p.code or any(current[k]["sku_outer_id"] != v for k, v in targets.items()):
        if remote["outerId"] != p.code:
            require(not await find_remote_item(client, p.code), "目标主编码已经存在于快麦")
        fields = {key: remote.get(field, getattr(item, key)) for key, field in _READBACK_ITEM_FIELDS.items()}
        outgoing = ItemModel(outer_id=p.code, sys_item_id=item.sys_item_id, **fields)
        outgoing.extend_pics = remote.get("extendPics", item.extend_pics)
        payload = _build_payload(
            outgoing, [ItemSkuModel(**{**v, "sku_outer_id": expected[key]}) for key, v in current.items()], title=outgoing.title, active=int(remote.get("activeStatus", item.active_status))
        )
        try:
            await client.add_or_update_item(payload)
        except Exception:
            # 写入超时可能已生效，只回读，不重发。
            pass
        confirmed = await client.get_item(sys_item_id=item.sys_item_id, whether_return_purchase=1)
        actual = {k: v["sku_outer_id"] for k, v in remote_rows(confirmed, item).items()}
        require(confirmed.get("outerId") == p.code and actual == expected, "快麦改码回读不一致，请核对后重试")
    item.outer_id = source.outer_id = p.code
    source.sku_links = links
    for key, archive in local_by_id.items():
        archive.sys_sku_id = key
        archive.sku_outer_id = targets[key]
    for mirror in await db.scalars(select(MirrorModel).where(MirrorModel.sys_item_id == str(item.sys_item_id)).with_for_update()):
        payload = {**mirror.payload, "outerId": p.code}
        sku_id = int(payload.get("sysSkuId") or 0)
        old_code = payload.get("skuOuterId")
        if sku_id in targets:
            payload["skuOuterId"] = targets[sku_id]
        elif old_code in renamed:
            require(not sku_id, "映射副本规格 ID 冲突，请同步映射后重试")
            payload["skuOuterId"] = renamed[old_code]
        mirror.payload = payload
    await db.flush()


async def sync_codes(db, identifier, redis):
    p = await db.scalar(select(CapturedProduct).where(CapturedProduct.id == identifier).with_for_update().execution_options(populate_existing=True))
    if not p or p.is_deleted:
        raise CustomException(msg="商品不存在或已删除")
    if p.code_sync_status in ("pending", "failed"):
        bindings = []
        try:
            async with db.begin_nested():
                await _sync(db, p, KuaimaiClient(redis), bindings)
        except Exception as exc:
            for local_id, remote_id in bindings:
                archive = await db.get(ItemSkuModel, local_id)
                if archive and not archive.sys_sku_id:
                    archive.sys_sku_id = remote_id
            p.code_sync_status = "failed"
            p.code_sync_error = str(exc) if isinstance(exc, SyncConflict) else "快麦同步异常，请核对档案后重试"
        else:
            p.code_sync_status, p.code_sync_error = "synced", None
        await db.flush()
    return {"code_sync_status": p.code_sync_status, "code_sync_error": p.code_sync_error}
