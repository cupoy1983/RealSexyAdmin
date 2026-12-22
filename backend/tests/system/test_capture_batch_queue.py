from uuid import uuid4

import pytest

from app.plugin.infra.crawler.product_jobs.capture_batches import BatchSubmit, CaptureBatches, canonical_shop
from app.plugin.infra.crawler.product_jobs.store import JobStore


def test_batch_follows_single_priority_retry_and_cached_reuse(tmp_path):
    now = [1000]
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now[0])
    batches = CaptureBatches(store)
    url = "https://detail.1688.com/offer/123.html"
    single_url = "https://detail.1688.com/offer/456.html"
    data = BatchSubmit(links=[url, url], session_name="test", request_id=uuid4(), actor_id=1)
    batch = batches.submit("owner", data)["batches"][0]
    assert batches.submit("owner", data)["replayed"]
    assert batches.submit("owner", data.model_copy(update={"request_id": uuid4()}))["skipped"] == 1
    single, _ = store.submit("owner", "test-single", {"platform": "1688", "url": single_url, "session_name": "test"})
    assert store.claim(batches)["job_id"] == single["job_id"]
    store.finish(single["job_id"], "succeeded", result={"title": "Single"}, batches=batches)
    failure = store.claim(batches)
    store.finish(failure["job_id"], "failed", reason="timeout", batches=batches)
    now[0] += 59
    assert store.claim(batches) is None
    now[0] += 1
    running = store.claim(batches)
    store.recover()
    batches.recover()
    assert store.get("owner", running["job_id"])["state"] == "failed"
    retry = store.claim(batches)
    store.finish(retry["job_id"], "succeeded", result={"title": "Batch"}, batches=batches)
    assert batches.overview("owner")["batches"][0]["succeeded"] == 1
    batches.control("owner", "delete", batch)
    reused = batches.submit("owner", data.model_copy(update={"request_id": uuid4()}))["batches"][0]
    assert batches.items("owner", reused, 1, 20)["rows"][0]["state"] == "ready"
    assert store.claim(batches) is None


def test_shop_url_only_allows_homepage():
    assert canonical_shop("https://sample.1688.com/?ref=1") == "https://sample.1688.com/"
    for bad in ("https://detail.1688.com/", "https://sample.1688.com/offer/123.html", "https://sample.1688.com.evil.test/"):
        with pytest.raises(ValueError):
            canonical_shop(bad)

def test_review_commit_uses_version_result_and_lease(tmp_path):
    from app.plugin.infra.crawler.product_jobs.schema import JobError

    store = JobStore(tmp_path / "jobs.sqlite3")
    batches = CaptureBatches(store)
    url = "https://detail.1688.com/offer/123.html"
    request = BatchSubmit(links=[url], session_name="test", request_id=uuid4(), actor_id=1)
    batches.submit("owner", request)
    job = store.claim(batches)
    store.finish(job["job_id"], "succeeded", result={"title": "Fixture"}, batches=batches)
    entry = batches.reviews("owner", "ready", None, "Fixture", 1, 20)["rows"][0]
    assert batches.change_review("owner", entry["id"], 0, 1, patch={"title": "Edited"})["version"] == 1
    with pytest.raises(JobError, match="review_version_changed"):
        batches.change_review("owner", entry["id"], 0, 2, patch={"title": "Stale"})
    import_id = uuid4().hex
    item = {"id": entry["id"], "version": 1, "source_job_id": job["job_id"]}
    batches.enqueue_import("owner", import_id, 1, [item])
    assert batches.claim_import("other") is None
    ticket = batches.claim_import("owner")
    assert batches.claim_import("owner") is None
    with pytest.raises(JobError, match="review_state_changed"):
        batches.import_result("owner", {**ticket, "lease_token": "wrong", "state": "succeeded"})
    batches.import_result("owner", {**ticket, "state": "succeeded"})
    assert batches.reviews("owner","stored",None,"",1,20)["total"] == 1
    assert batches.imports("owner")[0]["succeeded"] == 1


@pytest.mark.asyncio
async def test_store_listing_uses_pages_without_visiting_product_details(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import ali1688

    class Locator:
        def __init__(self, page, kind):
            self.page, self.kind = page, kind
            self.first = self

        async def count(self):
            return int(self.kind != "catalog")

        async def is_visible(self):
            return self.kind != "catalog"

        async def is_enabled(self):
            return not (self.kind == "next" and self.page.index == 2)

        async def wait_for(self, **_kwargs):
            return None

        async def get_attribute(self, _name):
            return None

        async def click(self, **_kwargs):
            assert self.kind == "next"
            self.page.index += 1

        async def evaluate_all(self, _script):
            return [{"href": f"https://detail.1688.com/offer/{identifier}.html", "title": "Fixture", "image": ""}
                    for identifier in ([101, 102] if self.page.index == 1 else [102, 103])]

    class Page:
        url = "https://fixture.1688.com/"
        index = 1

        def get_by_text(self, pattern):
            kind = "next" if "下一页" in pattern.pattern else ("count" if "共" in pattern.pattern else "catalog")
            return Locator(self, kind)

        def get_by_role(self, _role, name):
            return self.get_by_text(name)

        def on(self, _event, _callback):
            pass

        def remove_listener(self, _event, _callback):
            pass

        def locator(self, _selector):
            return Locator(self, "links")

        async def wait_for_function(self, _script, **_kwargs):
            return None

    async def access(*_args, **_kwargs):
        return {"state": "valid"}

    monkeypatch.setattr(ali1688, "inspect_access", access)
    seen = []
    result = await ali1688.discover_shop(Page(), {
        "url": Page.url, "shop_interval": 0, "shop_progress": lambda *entry: seen.append(entry),
    }, {})
    assert result["complete"] and result["pages"] == 2
    assert len(result["products"]) == 3
    assert seen == [(1,2),(2,3)]


def test_manual_retry_only_requeues_requested_failure(tmp_path):
    now = [1000]
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now[0])
    batches = CaptureBatches(store)
    from app.plugin.infra.crawler.product_jobs.capture_batches import BatchSettings

    batches.settings("owner", BatchSettings(retries=0))
    urls = [f"https://detail.1688.com/offer/{offer}.html" for offer in [123, 456]]
    batch_id = batches.submit("owner", BatchSubmit(links=urls,session_name="test",request_id=uuid4(),actor_id=1))["batches"][0]
    for _ in urls:
        job = store.claim(batches)
        store.finish(job["job_id"],"failed",reason="timeout",batches=batches)
        now[0] += 31
    failed = batches.items("owner",batch_id,1,20)["rows"]
    assert [row["state"] for row in failed] == ["failed","failed"]
    batches.control("owner","retry",batch_id,failed[1]["id"])
    items = batches.items("owner",batch_id,1,20)["rows"]
    assert [row["state"] for row in items] == ["failed","queued"]

@pytest.mark.parametrize("jsonp", [False, True])
def test_shop_response_product_ids_and_metadata(jsonp):
    import json
    from app.plugin.infra.crawler.product_jobs.ali1688 import shop_response_products

    response = json.dumps({"data": {"content": {"offerList": [
        {"id": "123456", "subject": "Fixture", "offerPrice": "19.90", "offerImages": ["//img.alicdn.com/fixture.png"]},
        {"id": "234567", "subject": "Card", "offerImages": [{"imageURI": "img/ibank/sample.jpg"}]},
        {"id": "javascript:alert(1)", "subject": "Invalid"},
    ]}}})
    if jsonp:
        response = f"mtopjsonp7({response});"
    assert shop_response_products(response) == [{
        "url": "https://detail.1688.com/offer/123456.html",
        "title": "Fixture",
        "price": 19.9,
        "image": "https://img.alicdn.com/fixture.png",
    }, {
        "url": "https://detail.1688.com/offer/234567.html",
        "title": "Card",
        "price": None,
        "image": "https://cbu01.alicdn.com/img/ibank/sample.jpg",
    }]
    assert shop_response_products('{"data":{"offerModuleList":[]}}') is None


@pytest.mark.asyncio
async def test_shop_discovery_waits_for_delayed_catalog_and_list_before_url_changes(monkeypatch):
    from app.plugin.infra.crawler.product_jobs import ali1688

    class Catalog:
        first = property(lambda self: self)
        visible = False
        clicked = False

        async def is_visible(self):
            return self.visible

        async def wait_for(self, *, state, timeout):
            assert state == "visible" and timeout > 0
            self.visible = True

        async def click(self, *, timeout):
            assert self.visible
            self.clicked = True

    class EmptyLinks:
        async def count(self):
            return 0

    class Body:
        async def inner_text(self, *, timeout):
            return "共 1 件相关产品"

    class Page:
        url = "https://fixture.1688.com/"

        def get_by_text(self, _pattern):
            return catalog

        def locator(self, selector):
            return Body() if selector == "body" else EmptyLinks()

    class Responses:
        async def read(self, seen, *, timeout):
            assert catalog.clicked and not seen
            return [{"url": "https://detail.1688.com/offer/123.html"}]

    async def access(*_args, **_kwargs):
        return {"state": "valid"}

    catalog = Catalog()
    monkeypatch.setattr(ali1688, "inspect_access", access)
    result = await ali1688.read_shop_pages(Page(), {}, {}, "fixture.1688.com", Responses())
    assert catalog.clicked and result["complete"] and result["displayed_total"] == 1
