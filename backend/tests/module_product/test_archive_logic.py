"""商品档案 B 类测试：补链、过滤、读写映射、编码生成与新增报文（不连库、不调快麦）。"""

from types import SimpleNamespace

from app.plugin.module_product.archive.kuaimai_sync import _build_cat_nodes, _fullname_paths, _to_ts
from app.plugin.module_product.archive.kuaimai_writeback import (
    _build_payload,
    apply_readback_images,
    build_create_payload,
    infer_code_prefix,
    next_outer_id,
    sku_outer_id,
)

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
    """sales price 读 priceOutput 写 sellingPrice；SKU 编码读 skuOuterId 写 outerId；A23 重量/保质期也带齐。"""
    item = SimpleNamespace(
        outer_id="A-1", sys_item_id=555, title="原名称", active_status=1, pic_path="http://p",
        extend_pics=["http://1"], price_output=12.5, purchase_price=8.0,
        weight=0.05, period_cast=730,
    )
    sku = SimpleNamespace(
        sys_sku_id=777, sku_outer_id="A-1-1", properties_name="颜色:红", sku_pic_path="http://s",
        price_output=13.0, purchase_price=9.0, weight=0.04, active_status=0,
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
    # 编辑/停用提交完整字段：新增时写的重量与保质期必须带上，否则第一次编辑就会冲成 0
    assert payload["weight"] == 0.05 and payload["periodCast"] == 730
    assert payload["skus"][0]["weight"] == 0.04


def test_infer_code_prefix_from_existing_codes() -> None:
    """商品A17：按叶子类目下存量主商家编码去掉末尾 3 位序号反推前缀。"""
    assert infer_code_prefix(["NY-FJB001", "NY-FJB002", "NY-FJB017"]) == "NY-FJB"
    assert infer_code_prefix(["SM-ZCS001"]) == "SM-ZCS"
    assert infer_code_prefix(["QTCR001", "QTCR027"]) == "QTCR"
    # 多前缀冲突、无数字序号、空都不自动写，留管理员手工兜底
    assert infer_code_prefix(["NY-FJB001", "SM-ZCS001"]) is None
    assert infer_code_prefix(["备用", "无编码"]) is None
    assert infer_code_prefix([]) is None


def test_next_outer_id_takes_local_max_plus_one() -> None:
    """主编码＝前缀 + 3 位序号，取本地副本里该前缀已用最大 +1（商品A9）。"""
    assert next_outer_id("SM-ZCS", []) == "SM-ZCS001"
    assert next_outer_id("SM-ZCS", ["SM-ZCS001", "SM-ZCS004", "SM-ZCS012"]) == "SM-ZCS013"
    # 规格编码、别的前缀、非数字后缀都不该被当成主编码序号
    assert next_outer_id("SM-ZCS", ["SM-ZCS001", "SM-ZCS001-01", "NY-FJB001", "SM-ZCS-备用"]) == "SM-ZCS002"


def test_sku_outer_id_is_two_digits() -> None:
    """规格编码＝主编码 + '-' + 两位序号（存量实测 SM-ZCS001-01）。"""
    assert sku_outer_id("SM-ZCS001", 1) == "SM-ZCS001-01"
    assert sku_outer_id("JS-BYT001", 4) == "JS-BYT001-04"


def test_build_create_payload_fixed_fields() -> None:
    """商品A11–A14／A23：type=0、单个末级 sellerCids、≥1 规格、销售价不填、重量/保质期可选。"""
    payload = build_create_payload(
        outer_id="SM-ZCS001",
        title="测试商品",
        seller_cat_cid=123456,
        skus=[
            {"sku_outer_id": "SM-ZCS001-01", "properties_name": "红色", "purchase_price": 12.5, "weight": 0.05},
            {"sku_outer_id": "SM-ZCS001-02", "properties_name": "蓝色"},
        ],
    )
    assert payload["itemRequestType"] == 0
    assert payload["sellerCids"] == [123456]
    assert payload["activeStatus"] == 1
    assert "sellingPrice" not in payload and "purchasePrice" not in payload
    assert "weight" not in payload and "periodCast" not in payload
    assert payload["skus"][0]["outerId"] == "SM-ZCS001-01"
    assert payload["skus"][0]["propertiesName"] == "红色"
    assert payload["skus"][0]["purchasePrice"] == 12.5
    assert payload["skus"][0]["weight"] == 0.05
    assert "weight" not in payload["skus"][1]
    # 销售价即便从旧调用方误传也绝不写入（商品A23 去掉销售价）
    priced = build_create_payload(
        outer_id="A001",
        title="x",
        seller_cat_cid=1,
        skus=[{"sku_outer_id": "A001-01", "properties_name": "默认"}],
        purchase_price=3.0,
        weight=0.12,
        period_cast=730,
    )
    assert "sellingPrice" not in priced
    assert priced["purchasePrice"] == 3.0
    assert priced["weight"] == 0.12 and priced["periodCast"] == 730


def test_build_create_payload_with_images() -> None:
    """商品A27／A30：只传主图与规格图 URL，不传辅图。"""
    payload = build_create_payload(
        outer_id="SM-ZCS001",
        title="测试商品",
        seller_cat_cid=123456,
        pic_path="https://img.example/main.png",
        skus=[
            {"sku_outer_id": "SM-ZCS001-01", "properties_name": "红色",
             "sku_pic_path": "https://img.example/red.png"},
            {"sku_outer_id": "SM-ZCS001-02", "properties_name": "蓝色"},
        ],
    )
    assert payload["picPath"] == "https://img.example/main.png"
    assert "extendPics" not in payload  # 商品A30 不要辅图
    assert payload["skus"][0]["picPath"] == "https://img.example/red.png"
    assert "picPath" not in payload["skus"][1]
    # 不传图片时报文里一个图片字段都不出现，不影响老调用方
    plain = build_create_payload(
        outer_id="A001", title="x", seller_cat_cid=1,
        skus=[{"sku_outer_id": "A001-01", "properties_name": "默认"}],
    )
    assert "picPath" not in plain and "extendPics" not in plain
    assert "picPath" not in plain["skus"][0]


def test_apply_readback_images_ignores_placeholder_and_aux() -> None:
    """商品A29／A30：回读校正主图与规格图；占位图不覆盖，辅图不在回读范围。"""
    item = SimpleNamespace(pic_path="https://1688.example/main.jpg",
                           extend_pics=["https://1688.example/1.jpg"])
    sku1 = SimpleNamespace(sku_outer_id="SM-ZCS001-01", sku_pic_path="https://1688.example/red.jpg")
    sku2 = SimpleNamespace(sku_outer_id="SM-ZCS001-02", sku_pic_path=None)
    remote = {
        "picPath": "https://erp-storage-img-new.superboss.cc/1/image.png",
        "skus": [
            {"skuOuterId": "SM-ZCS001-01", "skuPicPath": "https://erp-storage-img-new.superboss.cc/1/red.png"},
            {"skuOuterId": "SM-ZCS001-02", "skuPicPath": "/resources/css/build/images/no_pic.png"},
            {"skuOuterId": "SM-ZCS001-99", "skuPicPath": "https://x/other.png"},
        ],
    }
    changed = apply_readback_images(item, [sku1, sku2], remote)
    assert item.pic_path == "https://erp-storage-img-new.superboss.cc/1/image.png"
    assert sku1.sku_pic_path == "https://erp-storage-img-new.superboss.cc/1/red.png"
    assert sku2.sku_pic_path is None  # 占位图不能覆盖
    assert item.extend_pics == ["https://1688.example/1.jpg"]  # 辅图不再采集，回读也不碰它
    assert changed == ["pic_path", "sku:SM-ZCS001-01"]

    # 空/异常回读一律不动本地副本
    before = (item.pic_path, sku1.sku_pic_path)
    assert apply_readback_images(item, [sku1, sku2], None) == []
    assert apply_readback_images(item, [sku1, sku2], {"picPath": "/resources/css/build/images/no_pic.png"}) == []
    assert (item.pic_path, sku1.sku_pic_path) == before


def test_sku_main_image_fallback_preserves_capture_image() -> None:
    from app.plugin.module_product.archive.kuaimai_sync import _sku_fields

    main = "https://1688.example/main.jpg"
    red = "https://1688.example/red.jpg"
    item = SimpleNamespace(pic_path=main)
    sku = SimpleNamespace(sku_outer_id="TEST-01", sku_pic_path=red)
    row = {"skuOuterId": "TEST-01", "skuPicPath": main}
    assert apply_readback_images(item, [sku], {"picPath": main, "skus": [row]}) == []
    assert sku.sku_pic_path == red
    assert _sku_fields(row, main)["sku_pic_path"] is None
    assert _sku_fields({**row, "skuPicPath": red}, main)["sku_pic_path"] == red
