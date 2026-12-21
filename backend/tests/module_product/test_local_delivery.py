"""本地发货设置的批次原子性、接口权限、同步隔离。"""
import asyncio
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from openpyxl import Workbook
from sqlalchemy import delete

from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.plugin.module_product.archive.local_delivery import LocalDeliveryService, parse_workbook
from app.plugin.module_product.archive.model import ItemModel, ItemSkuModel, SkuDeliveryModel
from app.plugin.module_product.archive.schema import DeliveryRowSchema, ItemOutSchema
from app.plugin.module_product.archive.service import ProductArchiveService


def workbook(rows):
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


@pytest.mark.parametrize("label,mode", [("未设置", "unset"), ("自发", "self"), ("代发", "dropship")])
def test_parse_three_modes(label, mode):
    assert parse_workbook(workbook([["规格编码", "发货方式"], ["FIXTURE-01", label]]))[0]["delivery_mode"] == mode


@pytest.mark.parametrize("rows", [[], [["错误表头", "发货方式"]], [["规格编码", "发货方式"]]])
def test_reject_empty_or_wrong_header(rows):
    with pytest.raises(CustomException):
        parse_workbook(workbook(rows))


@pytest.mark.parametrize("code,label", [(123, "自发"), ("=1+1", "自发"), ("FIXTURE-01", "错误")])
def test_invalid_cells_cannot_pass_preview(code, label):
    assert parse_workbook(workbook([["规格编码", "发货方式"], [code, label]]))[0]["error"]


def test_save_atomic_and_survives_replica_rebuild_without_remote(test_client):
    async def run():
        async with async_db_session() as db:
            try:
                item = ItemModel(sys_item_id=880001, outer_id="FIXTURE-DELIVERY", title="验证商品")
                db.add(item)
                await db.flush()
                sku = ItemSkuModel(item_id=item.id, sys_sku_id=880002, sku_outer_id="FIXTURE-DELIVERY-01", properties_name="默认")
                db.add(sku)
                await db.flush()
                service = LocalDeliveryService(db)
                view = ItemOutSchema.model_validate(item)
                await ProductArchiveService(None, db, None)._fill_details([view])
                assert view.skus[0].delivery_mode == "unset"
                with patch("app.plugin.module_product.archive.kuaimai_writeback.writeback", AsyncMock(side_effect=AssertionError("remote write"))), \
                     patch("app.plugin.infra.integration.kuaimai_cli.call", AsyncMock(side_effect=AssertionError("remote CLI"))):
                    for mode in ("self", "dropship", "unset"):
                        await service.save([DeliveryRowSchema(sku_code="FIXTURE-DELIVERY-01", delivery_mode=mode)], 1)
                        db.expire_all()
                        setting = await db.get(SkuDeliveryModel, "km:880001:880002")
                        assert setting.delivery_mode == mode
                    bad = workbook([["规格编码", "发货方式"], ["FIXTURE-DELIVERY-01", "自发"], ["MISSING", "代发"]])
                    assert not (await service.preview(bad))["valid"]
                    with pytest.raises(CustomException):
                        await service.save([DeliveryRowSchema(sku_code="FIXTURE-DELIVERY-01", delivery_mode="self"), DeliveryRowSchema(sku_code="MISSING", delivery_mode="self")], 1)
                    assert (await db.get(SkuDeliveryModel, "km:880001:880002")).delivery_mode == "unset"
                    duplicate = workbook([["规格编码", "发货方式"], ["FIXTURE-DELIVERY-01", "自发"], ["FIXTURE-DELIVERY-01", "代发"]])
                    assert all(r["error"] for r in (await service.preview(duplicate))["rows"])
                    await service.save([DeliveryRowSchema(sku_code="FIXTURE-DELIVERY-01", delivery_mode="dropship")], 1)
                # 副本 SKU 被删除再建、编码变化，稳定业务 ID 相同则保留本地设置。
                item_id = view.id
                await db.execute(delete(ItemSkuModel).where(ItemSkuModel.item_id == item_id))
                await db.flush()
                db.add(ItemSkuModel(item_id=item_id, sys_sku_id=880002, sku_outer_id="FIXTURE-RENAMED-01", properties_name="改名"))
                await db.flush()
                await ProductArchiveService(None, db, None)._fill_details([view])
                assert view.skus[0].delivery_mode == "dropship"
            finally:
                await db.rollback()
    asyncio.run(run())


def test_http_preview_apply_and_authorization(test_client):
    # 验证真实路由参数解析、上传字段以及未授权拒绝，不只调用 service。
    path = "/product/archive"
    assert test_client.put(path + "/delivery", json={"rows": []}).status_code == 401
    from app.config.setting import settings
    from app.core.base_schema import AuthSchema, CoreUserSchema
    from app.core.dependencies import get_current_user

    previous = settings.OPERATION_RECORD_METHOD
    settings.OPERATION_RECORD_METHOD = []
    test_client.app.dependency_overrides[get_current_user] = lambda: AuthSchema(user=CoreUserSchema(id=1, is_superuser=True))
    try:
        file = workbook([["规格编码", "发货方式"], ["NOT-FOUND", "自发"]])
        response = test_client.post(path + "/delivery-preview", files={"file": ("test.xlsx", file)})
        assert response.status_code == 200
        assert response.json()["data"]["valid"] is False
        response = test_client.put(path + "/delivery", json={"rows": [{"sku_code": "NOT-FOUND", "delivery_mode": "self"}]})
        assert response.json()["success"] is False
        assert test_client.put(path + "/delivery", json={"rows": [{"sku_code": "ANY", "delivery_mode": "invalid"}]}).status_code == 422
        response = test_client.get(path + "/delivery-template", )
        assert response.status_code == 200
        assert response.content[:2] == b"PK"
    finally:
        test_client.app.dependency_overrides.pop(get_current_user, None)
        settings.OPERATION_RECORD_METHOD = previous
