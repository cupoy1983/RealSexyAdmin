"""商品档案 A 类测试：9 个接口必须被动态路由发现并挂载。"""

from fastapi.testclient import TestClient

from tests.conftest import assert_route

PREFIX = "/product/archive"


def test_archive_routes_registered(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """只验路由存在，不依赖快麦凭据或同步数据。"""
    cases = [
        ("get", f"{PREFIX}/root-cats"),
        ("get", f"{PREFIX}/cat-tree"),
        ("get", f"{PREFIX}/list"),
        ("get", f"{PREFIX}/detail/1"),
        ("post", f"{PREFIX}/manual-sync"),
        ("put", f"{PREFIX}/update/1"),
        ("delete", f"{PREFIX}/delete/1"),
        ("put", f"{PREFIX}/cat-prefix"),
        ("post", f"{PREFIX}/create"),
    ]
    for method, path in cases:
        assert_route(test_client, method, path, auth=auth_headers)


def test_archive_list_query_shape(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """分页查询走通：空库也应返回 200 + items 数组。"""
    resp = test_client.get(f"{PREFIX}/list", params={"page_no": 1, "page_size": 10}, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert isinstance(body["data"]["items"], list)


def test_archive_cat_tree_shape(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """类目树新增 code_prefix / is_leaf 出参后，空库也应返回 200 + 数组。"""
    resp = test_client.get(f"{PREFIX}/cat-tree", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert isinstance(resp.json()["data"], list)


def test_auto_prefix_and_create_under_parent_cat(
    test_client: TestClient, auth_headers: dict[str, str]
) -> None:
    """商品A17 自动前缀 + 新增后点父类目能带出该商品（mock 快麦，不写生产档案）。"""
    import asyncio
    from unittest.mock import patch

    from app.core.database import async_db_session
    from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel, SellerCatModel

    root_cid, parent_cid, leaf_cid = 900001, 900002, 900003

    async def seed() -> None:
        async with async_db_session() as db:
            db.add_all([
                SellerCatModel(cid=root_cid, parent_cid=0, name="测试根", level=1,
                               full_name_path="测试根", root_cid=root_cid),
                SellerCatModel(cid=parent_cid, parent_cid=root_cid, name="测试父", level=2,
                               full_name_path="测试根/测试父", root_cid=root_cid),
                SellerCatModel(cid=leaf_cid, parent_cid=parent_cid, name="测试叶", level=3,
                               full_name_path="测试根/测试父/测试叶", root_cid=root_cid),
            ])
            await db.flush()
            for seq in (1, 2):
                item = ItemModel(sys_item_id=980000 + seq, outer_id=f"ZZT{seq:03d}", title=f"存量{seq}")
                db.add(item)
                await db.flush()
                db.add(ItemSellerCatModel(
                    item_id=item.id, seller_cat_cid=leaf_cid,
                    full_name_path='["测试根","测试父","测试叶"]', ordinal=0, is_leaf=True,
                ))
            await db.commit()

    asyncio.run(seed())

    class FakeKuaimaiClient:
        get_item_calls = 0

        def __init__(self, redis) -> None:
            self.redis = redis

        async def get_item(self, **kwargs):
            # 第一次是发布前判存，第二次是商品A29 发布后回读
            FakeKuaimaiClient.get_item_calls += 1
            if FakeKuaimaiClient.get_item_calls == 1:
                return None
            return {
                "picPath": "https://erp-storage-img-new.superboss.cc/9/main.png",
                "skus": [{
                    "skuOuterId": "ZZT003-01",
                    "skuPicPath": "https://erp-storage-img-new.superboss.cc/9/red.png",
                }],
            }

        async def add_or_update_item(self, payload: dict) -> dict:
            FakeKuaimaiClient.last_payload = payload  # type: ignore[attr-defined]
            return {"id": 987654, "sysItemId": 987654, "outerId": payload["outerId"]}

    with patch("app.plugin.module_product.archive.kuaimai_writeback.KuaimaiClient", FakeKuaimaiClient):
        resp = test_client.post(
            f"{PREFIX}/create",
            json={
                "seller_cat_cid": leaf_cid,
                "title": "新增测试商品",
                "weight": 0.05,
                "period_cast": 730,
                "pic_path": "https://img.example/main.png",
                "extend_pics": ["https://img.example/1.png"],
                "skus": [{"properties_name": "默认", "weight": 0.04,
                          "sku_pic_path": "https://img.example/red.png"}],
            },
            headers=auth_headers,
        )
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["outer_id"] == "ZZT003"
    assert body["data"]["sku_outer_ids"] == ["ZZT003-01"]
    # 商品A23：重量/保质期写进快麦报文，销售价一律不出现
    sent = FakeKuaimaiClient.last_payload  # type: ignore[attr-defined]
    assert sent["weight"] == 0.05 and sent["periodCast"] == 730
    assert "sellingPrice" not in sent
    assert sent["skus"][0]["weight"] == 0.04 and "sellingPrice" not in sent["skus"][0]
    # 商品A27：图片 URL 原样进快麦报文
    assert sent["picPath"] == "https://img.example/main.png"
    assert sent["extendPics"] == ["https://img.example/1.png"]
    assert sent["skus"][0]["picPath"] == "https://img.example/red.png"
    # 商品A29：发布成功后确实回读了一次，且本地副本以快麦返回值为准
    assert FakeKuaimaiClient.get_item_calls == 2

    from sqlalchemy import select

    from app.plugin.module_product.archive.model import ItemSkuModel

    async def load_images():
        async with async_db_session() as db:
            row = await db.get(ItemModel, body["data"]["id"])
            sku_rows = list(
                (await db.scalars(
                    select(ItemSkuModel).where(ItemSkuModel.item_id == row.id).order_by(ItemSkuModel.ordinal)
                )).all()
            )
            return row.pic_path, row.extend_pics, [s.sku_pic_path for s in sku_rows]

    pic, extend, sku_pics = asyncio.run(load_images())
    assert pic == "https://erp-storage-img-new.superboss.cc/9/main.png"
    assert extend == ["https://img.example/1.png"]  # 辅图不回显，保留提交值
    assert sku_pics == ["https://erp-storage-img-new.superboss.cc/9/red.png"]

    # 写回只放一个末级 sellerCids，但点父类目仍要能带出这个新商品
    linked = test_client.get(
        f"{PREFIX}/list",
        params={"page_no": 1, "page_size": 50, "seller_cat_cid": parent_cid},
        headers=auth_headers,
    )
    assert linked.status_code == 200, linked.text
    assert any(row["outer_id"] == "ZZT003" for row in linked.json()["data"]["items"])
