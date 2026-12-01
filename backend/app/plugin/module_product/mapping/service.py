"""1688 映射分页、绑定计划与兼容只读查询；写操作由本地副本流程统一编排。"""


from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.module_product.archive.model import ItemModel

from .schema import SelectionSchema


def public_row(row: dict) -> dict:
    """长整型标识符转字符串，身份与采购账号内部字段不发给浏览器。"""
    return {
        "id": str(row.get("id") or ""),
        "sys_item_id": str(row.get("sysItemId") or ""),
        "sys_sku_id": str(row.get("sysSkuId") or ""),
        "product_id": str(row.get("productId") or ""),
        "spec_id": str(row.get("specId") or ""),
        "spec_name": row.get("specName") or "无规格",
        "title": row.get("platformTitle") or "",
        "image": row.get("skuImage") or "",
        "price": row.get("platformPrice"),
        "outer_id": row.get("outerId") or "",
        "sku_outer_id": row.get("skuOuterId") or "",
        "properties_name": row.get("propertiesName") or "",
        "mapping_multiple": row.get("mappingMultiple"),
        "mapping_state": "已映射" if row.get("sysItemId") else "未映射",
    }


async def remote_rows(**filters: str) -> list[dict]:
    body = dict.fromkeys([
        "mappingStatus", "maxMappingMultiple", "minMappingMultiple", "platformQueryText",
        "platformQueryType", "platformStatus", "platformSupplierName", "sectionQueryLeft",
        "sectionQueryRight", "sectionQueryType", "specName", "supplierIds", "sysQueryText", "sysQueryType",
    ], "")
    body.update(platform="1688", pageSize="50", **filters)
    rows: list[dict] = []
    for page in range(1, 101):
        result = await cli.call(cli.PAGE, {**body, "pageNo": str(page)})
        records = result.get("records")
        if not isinstance(records, list) or "total" not in result:
            raise CustomException(msg="快麦映射分页结构异常，已停止处理")
        for group in records:
            if not isinstance(group.get("items"), list):
                raise CustomException(msg="快麦映射规格结构异常，已停止处理")
            rows.extend(group["items"])
        if filters.get("platformQueryType") == "productId" and any(
            str(row.get("productId")) != filters["platformQueryText"] for row in rows
        ):
            raise CustomException(msg="快麦返回了查询范围外的商品，已停止处理")
        if page * 50 >= int(result["total"]):
            return rows
        if not records:
            raise CustomException(msg="快麦映射分页数据不完整，请重新查询")
    raise CustomException(msg="该查询映射记录过多，请缩小范围")


def binding_plan(
    candidates: list[dict], existing: list[dict], selections: list[SelectionSchema], allowed: set[str],
) -> tuple[list[dict], list[dict]]:
    specs = {str(row.get("specId") or ""): row for row in candidates}
    if len(specs) != len(candidates):
        raise CustomException(msg="平台返回重复规格标识，无法安全匹配")
    seen: set[str] = set()
    save: list[dict] = []
    bind: list[dict] = []
    for choice in selections:
        if choice.spec_id in seen or choice.spec_id not in specs:
            raise CustomException(msg="规格选择重复或已失效，请重新读取商品")
        seen.add(choice.spec_id)
        if choice.sku_outer_id not in allowed:
            raise CustomException(msg="所选规格不属于当前启用商品，请刷新商品档案")
        matches = [r for r in existing if str(r.get("specId") or "") == choice.spec_id]
        bound = [r for r in matches if r.get("outerId") or r.get("skuOuterId")]
        same = [r for r in bound if r.get("skuOuterId") == choice.sku_outer_id]
        if same and (choice.mode == "keep" or len(bound) == 1):
            continue
        if not matches:
            save.append(specs[choice.spec_id])
            continue
        row_id = matches[0].get("id")
        if not row_id:
            raise CustomException(msg="快麦映射记录缺少 ID，已停止保存")
        bind.append({
            "id": int(row_id), "outerIds": [choice.sku_outer_id],
            "action": (2 if choice.mode == "replace" else 1) if bound else 0,
        })
    return save, bind


class MappingService:
    def __init__(self, db: AsyncSession, redis: Redis, user_id: int) -> None:
        self.db, self.redis, self.user_id = db, redis, user_id


    async def current(self, item_id: int) -> list[dict]:
        from .model import SourceModel
        item = await self.db.get(ItemModel, item_id)
        if item is None:
            raise CustomException(msg="商品不存在")
        from . import mirror
        rows = [r for r in await mirror.rows() if str(r.get("sysItemId")) == str(item.sys_item_id)]
        sources = list((await self.db.scalars(select(SourceModel).where(SourceModel.sys_item_id == item.sys_item_id))).all())
        ids = {str(r["productId"]) for r in rows} | {s.product_id for s in sources}
        result = []
        for pid in sorted(ids):
            records = await mirror.rows(pid)
            result.extend(public_row(r) for r in records)
            if not records:
                source = next((s for s in sources if s.product_id == pid), None)
                if source:
                    for link in source.sku_links or [{}]:
                        row = public_row({"productId": pid, "specName": link.get("source_spec_name"), "specId": link.get("spec_id")})
                        row["mapping_state"] = {"disabled": "未启用自动映射", "failed": "映射未完成", "pending": "待映射"}.get(source.mapping_state, "待核对")
                        result.append(row)
        return result
