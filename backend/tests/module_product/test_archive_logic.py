"""商品档案 B 类测试：补链、过滤、读写映射、新增阻塞（不连库、不调快麦）。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.base_schema import AuthSchema
from app.core.exceptions import CustomException
from app.plugin.module_product.archive.kuaimai_sync import _build_cat_nodes, _fullname_paths, _to_ts
from app.plugin.module_product.archive.kuaimai_writeback import _build_payload
from app.plugin.module_product.archive.service import ProductArchiveService

CATS = [
    {"cid": 100, "parentCid": 0, "name": "成人用品", "created": 1000, "modified": 1001},
    {"cid": 101, "parentCid": 100, "name": "子类A"},
    {"cid": 200, "parentCid": 999, "name": "孤儿父"},  # 父级不在返回集（实测 57 个）
]
ITEMS = [
    {"outerId": "A-1", "sellerCats": [{"fullName": '["成人用品","子类A","孤儿子"]'}]},
    {"outerId": "B-1", "sellerCats": [{"fullName": '["未分类"]'}]},
]


def test_fullname_is_json_string_not_array() -> None:
    """快麦 sellerCats[].fullName 实测是 JSON 字符串，不能直接当 list 用。"""
    assert _fullname_paths(ITEMS[0]) == [["成人用品", "子类A", "孤儿子"]]
    assert _fullname_paths({"sellerCats": [{"fullName": ["未分类"]}]}) == [["未分类"]]


def test_backfill_orphan_with_negative_cid() -> None:
    """孤儿父链用 fullName 补链，伪 cid 为负数，永不撞快麦真实 cid。"""
    root = CATS[0]
    scoped = [x for x in ITEMS if _fullname_paths(x)[0][0] == root["name"]]
    nodes = _build_cat_nodes(CATS, scoped, root)
    by_name = {n["name"]: n for n in nodes}
    assert set(by_name) == {"成人用品", "子类A", "孤儿子"}
    assert by_name["子类A"]["is_inferred"] is False
    assert by_name["孤儿子"]["is_inferred"] is True
    assert by_name["孤儿子"]["cid"] < 0
    assert by_name["孤儿子"]["parent_cid"] == 101


def test_unselected_root_is_filtered() -> None:
    """只选中「成人用品」时，「未分类」商品不进入补链结果。"""
    root = CATS[0]
    scoped = [x for x in ITEMS if _fullname_paths(x)[0][0] == root["name"]]
    assert len(scoped) == 1
    assert scoped[0]["outerId"] == "A-1"


def test_timestamp_parsing() -> None:
    assert _to_ts("1700000000") == 1700000000
    assert _to_ts("2026-11-21 22:22:00") is not None
    assert _to_ts(None) is None


def test_payload_maps_read_fields_to_write_fields() -> None:
    """sales price 读 priceOutput 写 sellingPrice；SKU 编码读 skuOuterId 写 outerId。"""
    item = SimpleNamespace(
        outer_id="A-1", sys_item_id=555, title="原名称", active_status=1, pic_path="http://p",
        extend_pics=["http://1"], price_output=12.5, purchase_price=8.0,
    )
    sku = SimpleNamespace(
        sys_sku_id=777, sku_outer_id="A-1-1", properties_name="颜色:红", sku_pic_path="http://s",
        price_output=13.0, purchase_price=9.0, active_status=0,
    )
    payload = _build_payload(item, [sku], title="待删除", active=0)
    assert payload["id"] == 555
    assert payload["sellingPrice"] == 12.5
    assert payload["purchasePrice"] == 8.0
    assert payload["skus"][0]["id"] == 777
    assert payload["skus"][0]["outerId"] == "A-1-1"
    assert payload["skus"][0]["sellingPrice"] == 13.0
    assert payload["skus"][0]["activeStatus"] == 0
    assert payload["title"] == "待删除" and payload["activeStatus"] == 0


def test_create_is_blocked_until_code_rule() -> None:
    """编码规则未给：新增直接抛错，不写库、不调快麦。"""
    service = ProductArchiveService(AuthSchema(), AsyncMock(), AsyncMock())
    with pytest.raises(CustomException, match="主商家编码前缀与自增规则尚未给出"):
        asyncio.run(service.create())
