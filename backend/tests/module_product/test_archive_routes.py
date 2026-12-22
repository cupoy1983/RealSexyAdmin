"""商品档案 A 类测试：9 个接口必须被动态路由发现并挂载。"""

import pytest
from fastapi.testclient import TestClient

from tests.conftest import assert_route

PREFIX = "/product/archive"


def test_archive_routes_registered(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    """只验路由存在，不依赖快麦凭据或同步数据。"""
    cases = [
        ("get", f"{PREFIX}/root-cats"),
        ("get", f"{PREFIX}/cat-tree"),
        ("get", f"{PREFIX}/sync-status"),
        ("get", f"{PREFIX}/list"),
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
    # 商品A27／A30：只传主图与规格图，不传辅图
    assert sent["picPath"] == "https://img.example/main.png"
    assert "extendPics" not in sent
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
    assert extend is None  # 商品A30 不要辅图，新增不写该字段
    assert sku_pics == ["https://erp-storage-img-new.superboss.cc/9/red.png"]

    # 写回只放一个末级 sellerCids，但点父类目仍要能带出这个新商品
    linked = test_client.get(
        f"{PREFIX}/list",
        params={"page_no": 1, "page_size": 50, "seller_cat_cid": parent_cid},
        headers=auth_headers,
    )
    assert linked.status_code == 200, linked.text
    assert any(row["outer_id"] == "ZZT003" for row in linked.json()["data"]["items"])


@pytest.mark.parametrize(("new_code", "new_sku_code"), [
    ("INC001", "INC001-01"), ("INC099", "INC001-01"), ("INC001", "INC001-09"),
])
def test_manual_sync_is_incremental_and_keeps_item_id(
    test_client: TestClient, new_code: str, new_sku_code: str,
) -> None:
    """商品A48：同步按业务键增量 upsert，重复同步不换商品 id；快麦已删的物理删。"""
    _ = test_client  # 只借用 fixture 的建表副作用
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from app.core.database import async_db_session
    from app.plugin.module_product.archive import kuaimai_sync
    from app.plugin.module_product.library.query_service import (
        get_by_product_code, get_kuaimai_by_product_code, get_kuaimai_by_sku_code,
    )
    from app.plugin.module_product.capture.pool_model import CodeOwner
    from app.plugin.module_product.archive.model import (
        ItemModel,
        ItemSellerCatModel,
        ItemSkuModel,
        SellerCatModel,
    )
    from app.plugin.module_product.mapping.model import MirrorModel, SourceModel

    root_cid, mid_cid, leaf_cid = 910001, 910002, 910003

    cats = [
        {"cid": root_cid, "parentCid": 0, "name": "同步根"},
        {"cid": mid_cid, "parentCid": root_cid, "name": "同步父"},
        {"cid": leaf_cid, "parentCid": mid_cid, "name": "同步叶"},
    ]

    def make_item(outer_id: str, sys_id: int, title: str, skus: list[dict]) -> dict:
        return {
            "outerId": outer_id,
            "sysItemId": sys_id,
            "title": title,
            "activeStatus": 1,
            "itemRequestType": 0,
            "sellerCats": [{"fullName": '["同步根","同步父","同步叶"]'}],
            "skus": skus,
        }

    sku_default = {"skuOuterId": "INC001-01", "sysSkuId": 940001, "propertiesName": "默认", "activeStatus": 1}
    batch_first = [
        make_item("INC001", 930001, "商品一", [sku_default]),
        make_item("INC002", 930002, "商品二", []),
    ]
    batch_second = [
        make_item(new_code, 930001, "商品一改名", [
            {**sku_default, "skuOuterId": new_sku_code},
            {"skuOuterId": "INC001-02", "propertiesName": "红色", "activeStatus": 1},
        ]),
        make_item("INC003", 930003, "商品三", []),
    ]

    class FakeClient:
        payload: list[dict] = batch_first

        def __init__(self, redis) -> None:
            self.redis = redis

        async def get_seller_cats(self) -> list[dict]:
            return cats

        async def get_classifies(self) -> list[dict]:
            return []

        async def list_items(self, page_no: int, page_size: int) -> dict:
            rows = FakeClient.payload if page_no == 1 else []
            return {"items": rows, "total": len(FakeClient.payload)}

    async def run() -> tuple[int, int, int, int, str, int]:
        auth = SimpleNamespace(user=SimpleNamespace(id=1))
        async with async_db_session() as db:
            # 清干净上一轮残留，测试可重复跑
            await db.execute(sa_delete(CodeOwner).where(
                CodeOwner.owner_type == "kuaimai", CodeOwner.product_id.in_([930001, 930002, 930003]),
            ))
            await db.execute(sa_delete(SourceModel).where(SourceModel.sys_item_id == 930001))
            await db.execute(sa_delete(MirrorModel).where(MirrorModel.id == "fixture-recode-104"))
            stale_items = list(
                (await db.scalars(select(ItemModel).where(ItemModel.root_cid == root_cid))).all()
            )
            if stale_items:
                ids = [row.id for row in stale_items]
                await db.execute(sa_delete(ItemSkuModel).where(ItemSkuModel.item_id.in_(ids)))
                await db.execute(
                    sa_delete(ItemSellerCatModel).where(ItemSellerCatModel.item_id.in_(ids))
                )
                await db.execute(sa_delete(ItemModel).where(ItemModel.id.in_(ids)))
            await db.execute(sa_delete(SellerCatModel).where(SellerCatModel.root_cid == root_cid))
            await db.commit()

            FakeClient.payload = batch_first
            with patch.object(kuaimai_sync, "KuaimaiClient", FakeClient):
                await kuaimai_sync._rebuild(auth, db, None, root_cid)  # noqa: SLF001
            first_ids = {
                row.outer_id: row.id
                for row in (await db.scalars(select(ItemModel))).all()
                if row.root_cid == root_cid
            }
            original_sku_id = await db.scalar(select(ItemSkuModel.id).where(
                ItemSkuModel.item_id == first_ids["INC001"], ItemSkuModel.sys_sku_id == 940001,
            ))
            original_links = [
                {"sku_outer_id": "INC001-01", "sys_sku_id": "940001", "mapping_id": "101", "source_sku_id": "201"},
                {"sku_outer_id": "INC001-01", "source_sku_id": "202", "spec_id": "legacy"},
                {"sku_outer_id": "INC001-01", "sys_sku_id": "940099", "mapping_id": "103"},
                {"sku_outer_id": "INC001-00", "mapping_id": "fixture-recode-104", "source_sku_id": "204"},
            ]
            db.add(MirrorModel(
                id="fixture-recode-104", product_id="100000001", sys_item_id="930001",
                payload={"sysSkuId": "940001", "skuOuterId": "INC001-00"},
            ))
            source = SourceModel(
                product_id="100000001",
                source_url="https://detail.1688.com/offer/100000001.html",
                sys_item_id=930001,
                outer_id="INC001",
                sku_links=original_links,
            )
            db.add(source)
            await db.flush()
            source_id = source.id

            FakeClient.payload = batch_second
            with patch.object(kuaimai_sync, "KuaimaiClient", FakeClient):
                await kuaimai_sync._rebuild(auth, db, None, root_cid)  # noqa: SLF001
            rows = {
                row.outer_id: row
                for row in (await db.scalars(select(ItemModel))).all()
                if row.root_cid == root_cid
            }
            old_product = await get_kuaimai_by_product_code(db, "INC001")
            new_product = await get_kuaimai_by_product_code(db, new_code)
            assert old_product["sys_item_id"] == new_product["sys_item_id"] == "930001"
            assert old_product["product_code"] == new_code
            old_sku = await get_kuaimai_by_sku_code(db, "INC001-01")
            new_sku = await get_kuaimai_by_sku_code(db, new_sku_code)
            assert old_sku["sys_sku_id"] == new_sku["sys_sku_id"] == "940001"
            assert old_sku["item_sku_id"] == new_sku["item_sku_id"] == original_sku_id
            assert old_sku["sku_code"] == new_sku_code
            assert await get_by_product_code(db, "INC001") is None
            assert await get_kuaimai_by_sku_code(db, "INC001-02") is None  # 快麦未返回稳定规格 ID
            linked_source = await db.get(SourceModel, source_id)
            assert linked_source is not None
            assert linked_source.outer_id == new_code
            assert linked_source.sku_links == [
                {**original_links[0], "sku_outer_id": new_sku_code},
                {**original_links[1], "sku_outer_id": new_sku_code, "sys_sku_id": "940001"},
                original_links[2],
                {**original_links[3], "sku_outer_id": new_sku_code, "sys_sku_id": "940001"},
            ]
            mirror = await db.get(MirrorModel, "fixture-recode-104")
            assert mirror is not None and mirror.payload["skuOuterId"] == "INC001-00"
            updated_sku = await db.get(ItemSkuModel, original_sku_id)
            assert updated_sku is not None and updated_sku.sku_outer_id == new_sku_code
            sku_count = len(
                (
                    await db.scalars(
                        select(ItemSkuModel).where(ItemSkuModel.item_id == rows[new_code].id)
                    )
                ).all()
            )
            path_count = len(
                (
                    await db.scalars(
                        select(ItemSellerCatModel).where(
                            ItemSellerCatModel.item_id == rows[new_code].id
                        )
                    )
                ).all()
            )
            cat_count = len(
                (await db.scalars(select(SellerCatModel).where(SellerCatModel.root_cid == root_cid))).all()
            )
            await db.commit()
            return (
                first_ids["INC001"],
                rows[new_code].id,
                len(rows),
                sku_count,
                rows[new_code].title,
                cat_count,
                path_count,
            )

    id_before, id_after, total, sku_count, title, cat_count, path_count = asyncio.run(run())
    assert id_before == id_after, "重复同步不能更换商品 id（其他模块按 id 引用）"
    assert total == 2, "INC002 快麦已删应被物理删，INC003 应新增"
    assert title == "商品一改名", "已有商品应更新快麦回传字段"
    assert sku_count == 2, "SKU 应按 (item_id, sku_outer_id) 增量 upsert"
    assert cat_count == 3, "根/父/叶三个真实类目各一条，重复同步不重复插入"
    assert path_count == 1, "路径按 (item_id, seller_cat_cid) 只留一条"


def test_archive_independent_category_paths(test_client: TestClient, monkeypatch) -> None:
    """同名叶、跨根、仅父级、重复同步和移出原根均保留正确的商品归属。"""
    import asyncio
    import json
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.core.database import async_db_session
    from app.plugin.module_product.archive import kuaimai_sync
    from app.plugin.module_product.archive.model import ItemModel, ItemSellerCatModel
    from app.plugin.module_product.archive.schema import ItemQueryParam
    from app.plugin.module_product.archive.service import ProductArchiveService

    cats = [
        {"cid": 810001, "parentCid": 0, "name": "甲根"},
        {"cid": 810002, "parentCid": 810001, "name": "子"},
        {"cid": 810003, "parentCid": 810001, "name": "子二"},
        {"cid": 810004, "parentCid": 0, "name": "乙根"},
        {"cid": 810005, "parentCid": 810004, "name": "子"},
    ]
    paths = [["甲根"], ["甲根", "子"], ["甲根", "子"], ["甲根", "子二"], ["乙根", "子"]]

    class Client:
        def __init__(self, redis):
            pass

        async def get_seller_cats(self):
            return cats

        async def get_classifies(self):
            return []

        async def list_items(self, page_no, page_size):
            return {"items": [{"outerId": "TEST-CAT", "sysItemId": 810006, "title": "多分类",
                               "sellerCats": [{"fullName": json.dumps(p)} for p in paths]}], "total": 1}

    monkeypatch.setattr(kuaimai_sync, "KuaimaiClient", Client)

    async def run():
        auth = SimpleNamespace(user=SimpleNamespace(id=1, is_superuser=True))
        async with async_db_session() as db:
            service = ProductArchiveService(auth, db, None)

            async def sync(root):
                await kuaimai_sync.manual_sync(auth, db, None, root)
                result = await db.execute(
                    select(ItemSellerCatModel.seller_cat_cid, ItemSellerCatModel.id)
                    .join(ItemModel, ItemModel.id == ItemSellerCatModel.item_id)
                    .where(ItemModel.sys_item_id == 810006)
                )
                return dict(result.all())

            assert set(await sync(810001)) == {810002, 810003}
            original = await sync(810004)
            assert set(original) == {810002, 810003, 810005}
            paths.reverse()
            assert await sync(810001) == original
            assert await sync(810004) == original
            for cid in (810001, 810002, 810003, 810004, 810005):
                page = await service.page(1, 10, ItemQueryParam(seller_cat_cid=cid))
                assert len(page.items) == 1
                assert len(page.items[0].cat_paths) == 3
            paths[:] = [["乙根"]]
            assert set(await sync(810001)) == {810004}
            assert not (await service.page(1, 10, ItemQueryParam(seller_cat_cid=810001))).items
            assert len((await service.page(1, 10, ItemQueryParam(seller_cat_cid=810004))).items) == 1

    asyncio.run(run())
