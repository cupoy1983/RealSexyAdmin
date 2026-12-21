"""采集前恢复来源关联，发布后只映射本次保留的同源规格。"""

import json
import re

from sqlalchemy import delete, select

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.infra.integration.kuaimai_client import KuaimaiClient
from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel, ItemSkuModel
from app.plugin.module_product.timing import timed

from . import mirror
from .model import SourceModel
from .schema import SelectionSchema, product_id
from .service import binding_plan


def canonical(source):
    pid = product_id(source)
    return pid, f"https://detail.1688.com/offer/{pid}.html"


def match_retained(links, candidates):
    """不按行号或模糊名称匹配；所有保留规格先验证，再产生写计划。"""
    selections = []
    used = set()
    for link in links:
        sid = link.get("source_sku_id") or ""
        matches = [r for r in candidates if sid and str(r.get("skuId")) == sid]
        if not matches:
            original = link.get("source_spec_name") or ""

            def values(value):
                return tuple(part.strip() for part in re.split(r"[>;]", value or ""))

            matches = [r for r in candidates if original and values(r.get("specName")) == values(original)]
            if not matches and original == "默认" and len(candidates) == 1:
                row = candidates[0]
                if str(row.get("skuId") or "0") == "0" and not row.get("specId"):
                    matches = [row]
        if len(matches) != 1:
            raise CustomException(msg="两端规格数据不一致，未自动写入映射，请到 1688 映射核对")
        spec = str(matches[0].get("specId") or "")
        if spec in used:
            raise CustomException(msg="来源规格对应不唯一，未自动写入映射")
        used.add(spec)
        link["spec_id"] = spec
        selections.append(SelectionSchema(spec_id=spec, sku_outer_id=link["sku_outer_id"]))
    return selections


@timed("capture.local_preflight")
async def preflight(auth, db, redis, source):
    pid, url = canonical(source)
    local = list((await db.scalars(select(SourceModel).where(SourceModel.product_id == pid))).all())
    active_sources = []
    for source_row in local:
        item = await db.scalar(select(ItemModel).where(ItemModel.sys_item_id == source_row.sys_item_id))
        if item is not None and (item.is_deleted or item.status != 0 or not item.active_status):
            await db.execute(delete(SourceModel).where(SourceModel.id == source_row.id))
            # 兼容本次修订前留下的软删除档案；正常同步导回的停用档案保留占号。
            if item.is_deleted:
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item.id))
                await db.execute(delete(ItemSellerCatModel).where(ItemSellerCatModel.item_id == item.id))
                await db.execute(delete(ItemModel).where(ItemModel.id == item.id))
        else:
            active_sources.append(source_row)
    if len({r.sys_item_id for r in active_sources}) > 1:
        return {"state": "multiple", "message": "该来源关联多个 ERP 商品，请前往 1688 映射管理"}
    if active_sources:
        return {"state": "exists", "outer_id": active_sources[0].outer_id, "source_id": active_sources[0].id,
                "message": "该来源商品已存在，请打开商品档案查看"}
    await mirror.ensure_ready(redis)
    rows = await mirror.rows(pid)
    checked_id = None
    item = None
    if not any(r.get("_pending") for r in rows):
        target_ids = {str(row["sysItemId"]) for row in rows if row.get("sysItemId")}
        if len(target_ids) == 1:
            checked_id = int(next(iter(target_ids)))
            item = await db.scalar(select(ItemModel).where(ItemModel.sys_item_id == checked_id))
            if item is None:
                deleted = await mirror.confirmed_deleted_items(KuaimaiClient(redis), target_ids)
                if deleted:
                    rows = await mirror.refresh_and_release_deleted(redis, pid, deleted)
    if any(r.get("_pending") for r in rows):
        raise CustomException(msg="该来源映射结果待确认，请先同步 1688 映射")
    if any((r.get("outerId") or r.get("skuOuterId")) and not r.get("sysItemId") for r in rows):
        raise CustomException(msg="快麦已有映射缺少 ERP 商品标识，请到 1688 映射核对")
    bound = [r for r in rows if r.get("sysItemId")]
    targets = {str(r["sysItemId"]) for r in bound}
    if len(targets) > 1:
        return {"state": "multiple", "message": "该 1688 商品映射到多个 ERP 商品，请前往商品档案的 1688 映射管理"}
    if not targets:
        return {"state": "new"}
    target = int(next(iter(targets)))
    if target != checked_id:
        item = await db.scalar(select(ItemModel).where(ItemModel.sys_item_id == target))
    if item is None:
        raise CustomException(msg="已有映射指向的商品尚未同步到本地，请先同步商品档案后重试")
    if item.is_deleted or item.status != 0 or not item.active_status:
        return {"state": "new"}
    links = [
        {
            "source_sku_id": str(r.get("skuId") or ""),
            "source_spec_name": r.get("specName") or "",
            "sku_outer_id": r.get("skuOuterId") or "",
            "spec_id": str(r.get("specId") or ""),
            "mapping_id": str(r.get("id") or ""),
            "sys_sku_id": str(r.get("sysSkuId") or ""),
        }
        for r in bound
    ]
    source_row = SourceModel(product_id=pid, source_url=url, sys_item_id=target, outer_id=item.outer_id,
                             sku_links=links, mapping_state="linked", mapping_message="已关联快麦已有映射")
    db.add(source_row)
    await db.flush()
    return {"state": "linked", "outer_id": item.outer_id, "source_id": source_row.id,
            "message": "已恢复快麦商品档案及来源关联，无需重复采集"}


def check_auto_mapping_targets(rows, sys_item_id):
    if any(r.get("_pending") for r in rows):
        raise CustomException(msg="该来源映射结果待确认，请先同步 1688 映射")
    if any(r.get("sysItemId") and str(r["sysItemId"]) != str(sys_item_id) for r in rows):
        raise CustomException(msg="该来源已有其他 ERP 商品映射，请前往 1688 映射管理")


@timed("capture.auto_mapping")
async def auto_map(db, redis, source, user_id, *, active_codes=None):
    await mirror.ensure_ready(redis)
    async with mirror.write_lock(redis):
        rows = await mirror.rows(source.product_id)
        check_auto_mapping_targets(rows, source.sys_item_id)
        links = [dict(r) for r in source.sku_links]
        selected_links = links if active_codes is None else [r for r in links if r["sku_outer_id"] in active_codes]
        if not selected_links:
            raise CustomException(msg="商品没有有效来源规格")
        if active_codes is not None and any(not r.get("source_sku_id") or not r.get("spec_id") for r in selected_links):
            raise CustomException(msg="代发规格缺少已核实的 1688 规格标识")
        expected = {r["sku_outer_id"]: r["spec_id"] for r in selected_links} if active_codes is not None else None
        try:
            selections = match_retained(selected_links, rows)
            candidates = rows
        except CustomException:
            fetched = await cli.call(cli.FETCH, {"platform": "1688", "platformSource": "1688", "productIds": source.product_id})
            candidates = fetched.get("result") or []
            if not candidates or any(str(r.get("productId")) != source.product_id for r in candidates):
                raise CustomException(msg="快麦返回的来源商品信息不一致")
            selections = match_retained(selected_links, candidates)
        if expected is not None and any(expected[s.sku_outer_id] != s.spec_id for s in selections):
            raise CustomException(msg="1688 来源规格与产品库不同，请人工核对")
        allowed = {s.sku_outer_id for s in selections}
        save, bind = binding_plan(candidates, rows, selections, allowed)
        if save:
            error = None
            try:
                await cli.call(cli.SAVE, {"purchaseProductInfoArr": json.dumps(save, ensure_ascii=True)})
            except CustomException as exc:
                error = exc
            # SAVE 不返回映射记录 ID，必须读回一次才能绑定。
            rows = await mirror.refresh(source.product_id)
            # 保存期间快麦可能已有其他目标；新鲜回读必须重新经过自动映射保护。
            check_auto_mapping_targets(rows, source.sys_item_id)
            pending, bind = binding_plan(candidates, rows, selections, allowed)
            if pending:
                raise error or CustomException(msg="快麦未保存所需规格，请到 1688 映射核对")
        if bind:
            for request in bind:
                await mirror.mark_pending(str(request["id"]))
            error = None
            try:
                await cli.call(cli.BIND, bind)
            except CustomException as exc:
                error = exc
            try:
                rows = await mirror.refresh(source.product_id)
            except Exception as exc:
                raise CustomException(msg="映射写入结果待确认，请先同步映射，勿重复发布商品") from exc
            if not all(any(str(r.get("specId") or "") == s.spec_id and r.get("skuOuterId") == s.sku_outer_id for r in rows) for s in selections):
                raise error or CustomException(msg="快麦回读未确认映射，请到 1688 映射核对")
        for link in selected_links:
            matched = next((r for r in rows if str(r.get("specId") or "") == link["spec_id"] and r.get("skuOuterId") == link["sku_outer_id"]), {})
            link["mapping_id"] = str(matched.get("id") or "")
            link["sys_sku_id"] = str(matched.get("sysSkuId") or "")
        source.sku_links = links
