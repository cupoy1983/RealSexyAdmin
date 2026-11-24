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
