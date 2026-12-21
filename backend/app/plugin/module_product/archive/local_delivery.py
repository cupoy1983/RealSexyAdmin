"""仅本地发货设置；不依赖快麦客户端，不提交事务。"""
from collections import Counter
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from sqlalchemy import select

from app.core.exceptions import CustomException

from .model import ItemModel, ItemSkuModel, SkuDeliveryModel
from .schema import DeliveryRowSchema

LABELS = {"unset": "未设置", "self": "自发", "dropship": "代发"}
MODES = {v: k for k, v in LABELS.items()}


def sku_key(item, sku):
    suffix = str(sku.sys_sku_id) if sku.sys_sku_id is not None else "code:" + sku.sku_outer_id
    return f"km:{item.sys_item_id}:{suffix}"


def parse_workbook(content):
    if len(content) > 5 * 1024 * 1024:
        raise CustomException(msg="文件不得超过 5 MB")
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(f.file_size for f in archive.infolist()) > 30 * 1024 * 1024:
                raise CustomException(msg="Excel 解压后过大，请减少行数")
        book = load_workbook(BytesIO(content), read_only=True, data_only=False)
        try:
            sheet = book.active
            if sheet is None or sheet.max_row > 2001 or sheet.max_column != 2:
                raise CustomException(msg="模板须为两列，最多 2000 条规格")
            cells = sheet.iter_rows()
            if [str(c.value or "").strip() for c in next(cells)] != ["规格编码", "发货方式"]:
                raise CustomException(msg="表头必须为：规格编码、发货方式")
            result = []
            for number, row in enumerate(cells, 2):
                if all(c.value is None for c in row):
                    continue
                code, label = (str(c.value or "").strip() for c in row)
                error = ""
                if any(c.data_type == "f" for c in row):
                    error = "不允许公式"
                elif not isinstance(row[0].value, str) or not code or len(code) > 64:
                    error = "规格编码须为非空文本（最长 64 字符）"
                elif label not in MODES:
                    error = "发货方式只能是未设置、自发、代发"
                result.append({"row": number, "sku_code": code, "delivery_mode": MODES.get(label, "unset"), "error": error})
            if not result:
                raise CustomException(msg="文件没有可更新的规格")
            return result
        finally:
            book.close()
    except (BadZipFile, KeyError, ValueError, StopIteration) as exc:
        raise CustomException(msg="无法读取 Excel，请使用 .xlsx 模板") from exc


class LocalDeliveryService:
    def __init__(self, db):
        self.db = db

    async def targets(self, codes):
        rows = (await self.db.execute(select(ItemModel, ItemSkuModel).join(
            ItemSkuModel, ItemSkuModel.item_id == ItemModel.id,
        ).where(ItemSkuModel.sku_outer_id.in_(codes), ItemModel.is_deleted.is_(False)))).all()
        targets = {}
        for item, sku in rows:
            targets.setdefault(sku.sku_outer_id, []).append((item, sku))
        return targets

    async def validate(self, rows):
        counts = Counter(r["sku_code"] for r in rows)
        targets = await self.targets(list(counts))
        for row in rows:
            matches = targets.get(row["sku_code"], [])
            if counts[row["sku_code"]] > 1:
                row["error"] = "文件内规格编码重复"
            elif len(matches) != 1:
                row["error"] = "找不到规格" if not matches else "规格编码不唯一，无法更新"
        return targets

    async def preview(self, content):
        rows = parse_workbook(content)
        await self.validate(rows)
        return {"rows": rows, "valid": not any(r["error"] for r in rows), "count": len(rows)}

    async def save(self, rows: list[DeliveryRowSchema], user_id: int):
        data = [{**r.model_dump(), "error": ""} for r in rows]
        targets = await self.validate(data)
        if any(r["error"] for r in data):
            raise CustomException(msg="规格校验失败，请重新预览；本次未保存", data=data)
        # 所有行先校验，再在请求事务内写入；按固定顺序防止批次互锁。
        for row in sorted(data, key=lambda r: r["sku_code"]):
            item, sku = targets[row["sku_code"]][0]
            key = sku_key(item, sku)
            # 同一稳定规格串行更新；新记录并发冲突由唯一主键拒绝，整批回滚。
            setting = await self.db.get(SkuDeliveryModel, key, with_for_update=True)
            if setting is None:
                setting = SkuDeliveryModel(sku_key=key)
                self.db.add(setting)
            setting.sku_outer_id = row["sku_code"]
            setting.delivery_mode = row["delivery_mode"]
            setting.updated_by = user_id
        await self.db.flush()
        return {"updated": len(data)}
