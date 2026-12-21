import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.exceptions import CustomException
from app.plugin.module_order import preparation


def test_matching_waits_for_original_sales_lines_and_deduplicates_requests(monkeypatch):
    create = AsyncMock(return_value={
        "mapping_state": "success", "sys_item_id": 3,
        "sku_links": [{"sku_outer_id": "TEST-1", "mapping_id": "mapped", "sys_sku_id": "4"}],
    })
    request_match = AsyncMock()
    lines = [{"id": key, "itemSysId": 3, "skuSysId": 4, "numIid": "10", "skuId": "11"} for key in ("a", "b")]
    detail = AsyncMock(side_effect=[{"userId": "7", "orders": lines[:1]}, {"userId": "7", "orders": lines}])
    monkeypatch.setattr(preparation, "ProductArchiveService", lambda *_: SimpleNamespace(create=create))
    monkeypatch.setattr(preparation.kuaimai_orders, "request_sku_match", request_match)
    monkeypatch.setattr(preparation.kuaimai_orders, "detail", detail)
    monkeypatch.setattr(preparation.asyncio, "sleep", AsyncMock())
    plan = object()
    targets = {key: (1, "TEST-1", "10", "11") for key in ("a", "b")}

    asyncio.run(preparation._publish_and_match(None, None, "sale", {1: plan}, targets, "7"))

    create.assert_awaited_once_with(plan)
    request_match.assert_awaited_once_with("10", "11")
    assert detail.await_count == 2


def test_purchase_mapping_failure_stops_before_smart_matching(monkeypatch):
    create = AsyncMock(return_value={"mapping_state": "failed"})
    request_match = AsyncMock()
    monkeypatch.setattr(preparation, "ProductArchiveService", lambda *_: SimpleNamespace(create=create))
    monkeypatch.setattr(preparation.kuaimai_orders, "request_sku_match", request_match)

    with pytest.raises(CustomException, match="映射结果待确认"):
        asyncio.run(preparation._publish_and_match(None, None, "sale", {1: object()}, {}, "7"))
    request_match.assert_not_called()



@pytest.mark.parametrize(("environment", "override", "expected_root"), [
    ("dev", None, 101),
    ("prod", None, 202),
    ("dev", "0", None),
    ("dev", "1", 101),
])
def test_preparation_reads_selected_env_file(tmp_path, monkeypatch, environment, override, expected_root):
    from app.core.ap_scheduler import scheduler
    from app.plugin.module_order import archive_plan, jobs

    monkeypatch.setattr(archive_plan, "ENV_DIR", tmp_path)
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.delenv("ORDER_DROPSHIP_CATEGORY_ROOT_ID", raising=False)
    monkeypatch.delenv("ORDER_DROPSHIP_PREPARATION_ENABLED", raising=False)
    if override is not None:
        monkeypatch.setenv("ORDER_DROPSHIP_PREPARATION_ENABLED", override)

    for name, root_id in (("dev", 101), ("prod", 202)):
        (tmp_path / f".env.{name}").write_text(
            chr(10).join((
                "ORDER_DROPSHIP_PREPARATION_ENABLED=1",
                f"ORDER_DROPSHIP_CATEGORY_ROOT_ID={root_id}",
                "",
            )),
            encoding="utf-8",
        )

    add_job = Mock()
    redis = SimpleNamespace(aclose=AsyncMock())
    redis_factory = Mock(return_value=redis)
    prepare = AsyncMock()
    monkeypatch.setattr(scheduler, "add_job", add_job)
    monkeypatch.setattr(jobs, "stream_lifespan", nullcontext)
    monkeypatch.setattr(jobs, "custom_poll_loop", AsyncMock())
    monkeypatch.setattr(jobs, "Redis", SimpleNamespace(from_url=redis_factory))
    monkeypatch.setattr(jobs, "async_db_session", lambda: nullcontext(SimpleNamespace(begin=nullcontext)))
    monkeypatch.setattr(jobs, "candidates", AsyncMock(return_value=["FIXTURE"]))
    monkeypatch.setattr(jobs, "prepare_order", prepare)

    async def run():
        async with jobs.order_lifespan(None):
            await jobs.prepare_orders(["FIXTURE"])

    archive_plan.preparation_settings.cache_clear()
    try:
        asyncio.run(run())
        registered = {call.kwargs["id"] for call in add_job.call_args_list}
        assert "order_dropship_prepare" not in registered
        if expected_root is None:
            redis_factory.assert_not_called()
            prepare.assert_not_awaited()
        else:
            prepare.assert_awaited_once()
            assert prepare.call_args.args[1:] == (redis, "FIXTURE", expected_root)
    finally:
        archive_plan.preparation_settings.cache_clear()


def library_item():
    return {"product_id": 7, "product_code": "TEST", "source_id": "123", "skus": [
        dict(product_sku_id=8, is_active=True, source_sku_id="11", source_spec_id=None),
        dict(product_sku_id=9, is_active=True, source_sku_id="12", source_spec_id="known"),
        dict(product_sku_id=10, is_active=False, source_sku_id=None, source_spec_id=None),
    ]}


@pytest.mark.parametrize("bad", [
    [], [{"productId": 999, "skuId": 11, "specId": "new"}],
    [{"productId": 123, "skuId": 11, "specId": "new"}] * 2,
    [{"productId": 123, "skuId": 11, "specId": "known"}],
    [{"productId": 123, "skuId": 11, "specId": "null"}],
    [{"productId": 123, "skuId": 13, "specId": "other"}],
])
def test_spec_lookup_rejects_uncertain_matches(monkeypatch, bad):
    product = library_item()
    fetch = AsyncMock(return_value={"result": [*bad, {"productId": 123, "skuId": 12, "specId": "known"}]})
    monkeypatch.setattr(preparation.kuaimai_cli, "call", fetch)
    with pytest.raises(CustomException):
        asyncio.run(preparation.verified_specs(product))
    assert product == library_item()


def test_complete_active_specs_skip_lookup(monkeypatch):
    product = library_item()
    product["skus"][0]["source_spec_id"] = "ready"
    fetch = AsyncMock()
    monkeypatch.setattr(preparation.kuaimai_cli, "call", fetch)
    assert asyncio.run(preparation.verified_specs(product)) == (product, [])
    fetch.assert_not_awaited()


@pytest.mark.parametrize("custom", [False, True])
def test_poll_prepares_before_draft_and_recovers_only_missing_archive(test_client, monkeypatch, custom):
    from datetime import datetime, timedelta
    from unittest.mock import MagicMock

    from app.core.database import async_db_session
    from app.plugin.module_ecommerce.fic_order.sync import sync_sales_order
    from app.plugin.module_ecommerce.store.model import BUSINESS_TYPE_SELF, TagModel
    from app.plugin.module_order import jobs, preflight, service

    now = datetime(2026, 12, 15, 2)
    # 补档时段校验和轮询均使用测试的北京时间 10 点，保留真实的开关和时段校验。
    from datetime import UTC
    from functools import partial

    monkeypatch.setattr(preparation, "purchase_gate", partial(service.purchase_gate, now=now.replace(tzinfo=UTC)))
    sid = "sale"
    line = {"id": "child", "outerId": "TEST-1", "num": 1, "numIid": "10", "skuId": "11"}
    sale = {"sid": sid, "userId": "7", "orders": [line]}
    store = preparation.StoreModel(kuaimai_shop_id="7", store_name="测试", platform="test", dropship_enabled=True,
                                   tags=[TagModel(tag_name="自营测试", business_type=BUSINESS_TYPE_SELF)])
    events = []

    def step(name, result):
        def record(*args, **kwargs):
            events.append(name)
            return result
        return AsyncMock(side_effect=record)

    for module in (jobs, preflight):
        monkeypatch.setattr(module, "preparation_enabled", lambda: True)
        monkeypatch.setattr(module, "category_root", lambda: 101)
    for module in (jobs, preparation):
        monkeypatch.setattr(module, "utcnow", lambda: now)
    for name in ("sync_orders", "sync_sales_refunds", "dispatch_orders", "sync_purchases", "audit_orders"):
        monkeypatch.setattr(jobs, name, AsyncMock())
    redis = MagicMock()
    redis.__aenter__.return_value = redis
    redis.exists = AsyncMock(return_value=False)
    redis.aclose = AsyncMock()
    monkeypatch.setattr(jobs, "Redis", SimpleNamespace(from_url=lambda *_: redis))
    monkeypatch.setattr(preparation, "inspect_sales_order", AsyncMock(return_value=(sale, store)))
    monkeypatch.setattr(preparation.OrderService, "classify", AsyncMock(return_value=("pending", "")))
    identity = dict(kind="library", product=library_item(), sku_code="TEST-1", cost=5)
    monkeypatch.setattr(preparation.ProcurementCatalog, "identity", AsyncMock(return_value=identity))
    fetch = step("fetch", {"result": [{"productId": 123, "skuId": 11, "specId": "new"},
                                     {"productId": 123, "skuId": 12, "specId": "known"}]})
    monkeypatch.setattr(preparation.kuaimai_cli, "call", fetch)
    monkeypatch.setattr(preparation, "prepare_archive", step("plan", object()))
    monkeypatch.setattr(preparation.kuaimai_orders, "unique_shop_sku", step("shop", {}))
    fill = step("fill", None)
    monkeypatch.setattr(preparation, "batch_fill_source_spec_ids", fill)
    create = step("create", {"mapping_state": "success", "sys_item_id": 3,
                             "sku_links": [{"sku_outer_id": "TEST-1", "mapping_id": "mapped", "sys_sku_id": "4"}]})
    monkeypatch.setattr(preparation, "ProductArchiveService", lambda *_: SimpleNamespace(create=create))
    monkeypatch.setattr(preparation.kuaimai_orders, "request_sku_match", step("match", None))
    monkeypatch.setattr(preparation.kuaimai_orders, "detail", step("detail", {
        **sale, "orders": [{**line, "itemSysId": 3, "skuSysId": 4}],
    }))
    monkeypatch.setattr(preflight, "inspect_purchase", step("inspect", {
        "ok": True, "draft_blocks": [], "draft_plan": {"sid": sid},
    }))
    monkeypatch.setattr(jobs.native_draft, "prepare", step("reserve", None))
    monkeypatch.setattr(jobs.native_draft, "send_once", AsyncMock())

    async def run():
        async with async_db_session() as db:
            db.add_all([
                preparation.OrderConfigModel(id=1, auto_purchase_enabled=True, payment_start=now - timedelta(days=1)),
                preparation.FicSyncCheckpointModel(task="refund", completed_through=now), store,
                *(preparation.SourceOrderModel(sid=key, shop_id="7", paid_at=now, source_status="WAIT_AUDIT",
                    state="paused", reason=reason, validation=validation, address={}, lines=[], synced_at=now)
                  for key, reason, validation in (
                      (sid, service.ARCHIVE_BLOCK, {"code": "draft_blocked"}),
                      ("unknown", "快麦建档或匹配结果未知，请核对后再处理", None),
                  )),
            ])
            await sync_sales_order(db, sale, now)
            await db.flush()
            with monkeypatch.context() as disabled:
                disabled.setattr(preflight, "preparation_enabled", lambda: False)
                assert await preflight.candidates(db, now) == []
            assert await preflight.candidates(db, now) == [sid]
            assert await preparation.candidates(db, ["other"]) == []
            for module in (jobs, preparation):
                monkeypatch.setattr(module, "async_db_session", lambda: nullcontext(db))
            monkeypatch.setattr(db, "begin", db.begin_nested)
            if custom:
                await jobs.custom_poll_cycle(30)
            else:
                await jobs.regular_poll("order_dropship_preflight")
            assert events == ["fetch", "plan", "shop", "fill", "create", "match", "detail", "inspect", "reserve"]
            assert (await db.get(preparation.SourceOrderModel, sid)).state == "pending"
            assert await preflight.candidates(db, now) == []
            await db.rollback()

    asyncio.run(run())
    fetch.assert_awaited_once_with(preparation.kuaimai_cli.FETCH, {
        "platform": "1688", "platformSource": "1688", "productIds": "123",
    })
    assert fill.await_args.args[1] == [dict(product_sku_id=8, source_id="123", source_sku_id="11", source_spec_id="new")]
    jobs.native_draft.send_once.assert_not_awaited()
