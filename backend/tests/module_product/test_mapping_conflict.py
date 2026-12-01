"""自动映射发现其他 ERP 目标后，在任何绑定请求前停止。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.module_product.mapping import mirror
from app.plugin.module_product.mapping.capture import auto_map
from tests.module_product.test_1688_mapping import Cache


def record(**extra):
    return {"id": "101", "productId": "12345", "skuId": "7", "specId": "red", "specName": "红", **extra}


def source():
    return SimpleNamespace(product_id="12345", sys_item_id=22, sku_links=[
        {"source_sku_id": "7", "source_spec_name": "红", "sku_outer_id": "TEST002-01"},
    ])


async def test_existing_foreign_target_stops_without_cli():
    with (
        patch.object(mirror, "ensure_ready", AsyncMock()),
        patch.object(mirror, "rows", AsyncMock(return_value=[record(sysItemId="11")])),
        patch.object(cli, "call", AsyncMock()) as call,
        patch.object(mirror, "mark_pending", AsyncMock()) as pending,
    ):
        with pytest.raises(CustomException, match="其他 ERP 商品"):
            await auto_map(None, Cache(), source(), 1)
    call.assert_not_awaited()
    pending.assert_not_awaited()


@pytest.mark.parametrize("foreign_on_other_spec", [False, True])
async def test_save_readback_foreign_target_stops_before_bind(foreign_on_other_spec):
    original = record()
    foreign = record(sysItemId="11", outerId="TEST001", skuOuterId="TEST001-01")
    if foreign_on_other_spec:
        foreign = {**foreign, "id": "103", "skuId": "8", "specId": "blue", "specName": "蓝"}
        recovered = [original, foreign]
    else:
        recovered = [foreign]
    confirmed = [*recovered, record(id="102", sysItemId="22", skuOuterId="TEST002-01")]
    with (
        patch.object(mirror, "ensure_ready", AsyncMock()),
        patch.object(mirror, "rows", AsyncMock(return_value=[])),
        patch.object(mirror, "refresh", AsyncMock(side_effect=[recovered, confirmed])) as refresh,
        patch.object(mirror, "mark_pending", AsyncMock()) as pending,
        patch.object(cli, "call", AsyncMock(side_effect=[{"result": [original]}, {}, {}])) as call,
    ):
        with pytest.raises(CustomException, match="其他 ERP 商品"):
            await auto_map(None, Cache(), source(), 1)
    assert [args.args[0] for args in call.await_args_list] == [cli.FETCH, cli.SAVE]
    refresh.assert_awaited_once_with("12345")
    pending.assert_not_awaited()


async def test_same_target_existing_mapping_is_retained_without_cli():
    current = source()
    with (
        patch.object(mirror, "ensure_ready", AsyncMock()),
        patch.object(mirror, "rows", AsyncMock(return_value=[record(sysItemId="22", skuOuterId="TEST002-01")])),
        patch.object(cli, "call", AsyncMock()) as call,
    ):
        await auto_map(None, Cache(), current, 1)
    call.assert_not_awaited()
    assert current.sku_links[0]["mapping_id"] == "101"
