import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.plugin.module_selection.collection import assistance as module
from app.plugin.module_selection.collection import service
from app.plugin.module_selection.collection.assistance import HumanAssistance
from app.plugin.module_selection.collection.runtime import CURRENT_ASSISTANCE
from app.plugin.module_selection.research.assistance_schema import AssistanceFrame


@pytest.mark.parametrize("confirmed", [True, False])
async def test_delivery_timeout_requires_fresh_confirmed_postal_code(confirmed):
    browser = SimpleNamespace(
        configure_delivery=AsyncMock(side_effect=TimeoutError("fixture control timeout")),
        evaluate=AsyncMock(side_effect=[
            {"blocked": None, "delivery": "China"},
            {"blocked": None, "delivery": "New York 10001" if confirmed else "China"},
        ]),
    )
    # Production dispatch intentionally checks the browser's type for this method.
    class Browser:
        async def configure_delivery(self, postal_code):
            await browser.configure_delivery(postal_code)

        async def evaluate(self, expression):
            return await browser.evaluate(expression)

    callback = AsyncMock(return_value=True)
    marker = CURRENT_ASSISTANCE.set(callback)
    try:
        if confirmed:
            assert await service.verify_delivery(Browser(), "10001") == "New York 10001"
        else:
            with pytest.raises(service.CollectionBlocked) as error:
                await service.verify_delivery(Browser(), "10001")
            assert error.value.code == "delivery_unverified"
    finally:
        CURRENT_ASSISTANCE.reset(marker)
    assert callback.await_args.kwargs == {"postal_code": "10001"}


@pytest.mark.parametrize("confirmed", [True, False])
async def test_operator_resume_cannot_accept_wrong_delivery(monkeypatch, confirmed):
    page = AsyncMock()
    page.on, page.remove_listener = Mock(), Mock()
    page.locator = lambda selector: None
    page.evaluate.return_value = {"width": 100, "height": 100}
    page.screenshot.return_value = b"\xff\xd8\xff\xd9"
    checks = [
        {"blocked": None, "delivery": "China"},
        {"blocked": None, "delivery": "New York 10001" if confirmed else "China"},
        {"blocked": None, "delivery": "China"},
    ]
    browser = SimpleNamespace(page=page, verify_host=lambda url: None, evaluate=AsyncMock(side_effect=checks))
    helper = HumanAssistance(None, "1/runs/2", "fixture-lease-token")
    helper.cooldown_after_verification = AsyncMock()
    commands = [{"id": "resume", "action": "resume"}]
    if not confirmed:
        commands.append({"id": "stop", "action": "stop"})
    helper.exchange = AsyncMock(side_effect=[None, *commands, None])
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    assert await helper(browser, "delivery_unverified", postal_code="10001") is confirmed
    assert helper.resolved is confirmed
    page.mouse.click.assert_not_awaited()
    assert helper.exchange.call_args_list[-1].args[0]["state"] == "closed"


def test_delivery_frame_uses_existing_image_validation():
    frame = AssistanceFrame(state="waiting", code="delivery_unverified", frame_id="a" * 32, image="/9j/2Q==")
    assert frame.code == "delivery_unverified"


@pytest.mark.parametrize("postal_code", [None, "10001"])
async def test_verification_masks_promotional_header_without_hiding_delivery_controls(monkeypatch, postal_code):
    capture = AsyncMock(return_value={"frame_id": "a" * 32, "image": "/9j/2Q==", "width": 100, "height": 100})
    monkeypatch.setattr(module, "frame", capture)
    browser = SimpleNamespace(page=object(), verify_host=lambda url: None,
                              evaluate=AsyncMock(return_value={"blocked": "human_verification"}))
    helper = HumanAssistance(None, "1/runs/2", "fixture-lease-token")
    helper.exchange = AsyncMock(side_effect=[None, {"id": "stop", "action": "stop"}, None])
    assert await helper(browser, "human_verification", postal_code=postal_code) is False
    selectors = capture.await_args.args[1].split(",")
    assert ("#navbar" in selectors) is (postal_code is None)
    assert "input[type=password]" in selectors and "#nav-link-accountList" in selectors


@pytest.mark.parametrize("resolved", [True, False])
async def test_delivery_reload_opens_challenge_assistance(monkeypatch, resolved):
    from app.plugin.module_selection.collection.crawlee_engine import PlaywrightPageBrowser

    class PageTimeout(TimeoutError):
        pass

    playwright_api = ModuleType("playwright.async_api")
    playwright_api.TimeoutError = PageTimeout
    monkeypatch.setitem(sys.modules, "playwright.async_api", playwright_api)

    async def confirm(_, **kwargs):
        if page.wait_for_function.await_count == 2:
            raise PageTimeout("fixture needs reload")

    control = SimpleNamespace(click=AsyncMock(), fill=AsyncMock(), count=AsyncMock(return_value=0))
    page = SimpleNamespace(
        url="https://www.amazon.com/",
        locator=lambda _: SimpleNamespace(first=control),
        wait_for_function=AsyncMock(side_effect=confirm),
        wait_for_selector=AsyncMock(),
        reload=AsyncMock(return_value=None),
    )
    browser = PlaywrightPageBrowser(page)
    browser.evaluate = AsyncMock(side_effect=[
        {"blocked": None, "delivery": "China"},
        {"blocked": "human_verification"},
        {"blocked": None, "delivery": "New York 10001"},
        {"blocked": None, "delivery": "New York 10001"},
    ])
    monkeypatch.setattr(service, "capture_failure", AsyncMock())
    callback = AsyncMock(return_value=resolved)
    marker = CURRENT_ASSISTANCE.set(callback)
    try:
        if resolved:
            assert await service.verify_delivery(browser, "10001") == "New York 10001"
        else:
            with pytest.raises(service.CollectionBlocked, match="人机验证"):
                await service.verify_delivery(browser, "10001")
    finally:
        CURRENT_ASSISTANCE.reset(marker)
    callback.assert_awaited_once_with(browser, "human_verification")
    page.reload.assert_awaited_once()
    assert page.wait_for_function.await_count == (3 if resolved else 2)


@pytest.mark.parametrize("second_action", ["resume", "stop"])
async def test_same_batch_reopens_assistance_after_successful_challenge(monkeypatch, second_action):
    monkeypatch.setattr(module, "frame", AsyncMock(return_value={"frame_id": "a" * 32}))
    detail = {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}}
    browser = SimpleNamespace(
        page=SimpleNamespace(url="https://www.amazon.com/dp/B000000001"), verify_host=lambda url: None,
        evaluate=AsyncMock(side_effect=[
            {"blocked": "captcha"}, detail,
            {"blocked": "human_verification"}, detail,
        ]),
    )
    helper = HumanAssistance(None, "45/runs/48", "fixture")
    helper.cooldown_after_verification = AsyncMock()
    helper.exchange = AsyncMock(side_effect=[
        None, {"id": "first", "action": "resume"}, None,
        None, {"id": "second", "action": second_action}, None,
    ])
    assert await helper(browser, "captcha") is True
    assert await helper(browser, "human_verification") is (second_action == "resume")
    assert helper.used and helper.resolved is (second_action == "resume")
    assert [call.args[0]["state"] for call in helper.exchange.await_args_list] == [
        "preparing", "waiting", "closed", "preparing", "waiting", "closed",
    ]


@pytest.mark.parametrize(("initial","reply","expected"), [(0, None, 300), (480, None, 480), (120, "720", 720), (300, "100000", 100000)])
async def test_verified_cooldown_waits_before_resuming_same_browser(monkeypatch, initial, reply, expected):
    events = []
    def listen(_name, callback):
        if reply:
            callback(SimpleNamespace(url="https://www.amazon.com/challenge", frame=page.main_frame,
                                     headers={"retry-after": reply},
                                     request=SimpleNamespace(is_navigation_request=lambda: True)))

    page = SimpleNamespace(url="https://www.amazon.com/dp/B000000001", main_frame=object(),
                           on=Mock(side_effect=listen), remove_listener=Mock())
    browser = SimpleNamespace(page=page, verify_host=lambda url: None,
                              navigation_info={"retry_after_seconds": initial},
                              evaluate=AsyncMock(side_effect=[
                                  {"blocked": "captcha"},
                                  {"blocked": None, "detail": {"asin": "B000000001", "title": "Fixture"}},
                              ]))
    helper = HumanAssistance(None, "45/runs/49", "fixture")
    helper.handler_deadline = Mock(when=Mock(return_value=1000))

    async def exchange(payload=None):
        events.append(payload["state"] if payload else "lease")
        return {"id": "confirmed", "action": "resume"} if payload and payload["state"] == "waiting" else None

    async def sleep(seconds):
        events.append(seconds)

    helper.exchange = AsyncMock(side_effect=exchange)
    monkeypatch.setattr(module, "frame", AsyncMock(return_value={"frame_id": "a" * 32}))
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    assert await helper(browser, "captcha")
    assert events == ["preparing", "waiting", "cooldown", expected, "lease", "closed"]
    helper.handler_deadline.reschedule.assert_called_once_with(1000 + expected)
    page.remove_listener.assert_called_once_with("response", page.on.call_args.args[1])


async def test_verified_cooldown_rejects_expired_lease(monkeypatch):
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    helper = HumanAssistance(None, "45/runs/49", "fixture")
    helper.exchange = AsyncMock(side_effect=RuntimeError("fixture lease rejected"))
    with pytest.raises(RuntimeError, match="无法确认采集租约"):
        await helper.cooldown_after_verification(0)
    helper.exchange.assert_awaited_once_with()


async def test_manual_reload_and_continue_use_original_page_and_confirm_postal(monkeypatch):
    page = SimpleNamespace(
        url="https://www.amazon.com/s?k=fixture",
        reload=AsyncMock(),
    )
    original_url = page.url

    def evaluate(_script):
        return next(snapshots)

    def accept_detail(payload):
        command = next(commands)
        if command and command["id"] == "check-right":
            page.url = "https://www.amazon.com/dp/B000000001"
        return command

    snapshots = iter([
        {"blocked": "human_verification"},
        {"blocked": None, "delivery": "China"},
        {"blocked": None, "delivery": "China"},
        {"blocked": None, "delivery": "New York 10001", "detail": {"asin": "B000000001", "title": "Fixture"}},
    ])
    commands = iter([
        None, {"id": "reload", "action": "reload"}, None,
        {"id": "check-wrong", "action": "resume"}, {"id": "check-right", "action": "resume"}, None,
    ])
    browser = SimpleNamespace(
        page=page, verify_host=Mock(), record_navigation=Mock(),
        market_request=SimpleNamespace(postal_code="10001"),
        evaluate=AsyncMock(side_effect=evaluate), navigate=AsyncMock(),
    )
    monkeypatch.setattr(module, "frame", AsyncMock(return_value={"frame_id": "a" * 32}))
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    helper = HumanAssistance(None, "75/runs/80", "fixture")
    helper.exchange = AsyncMock(side_effect=accept_detail)
    helper.cooldown_after_verification = AsyncMock()

    assert await helper(browser, "human_verification")
    page.reload.assert_awaited_once_with(wait_until="commit", timeout=20000)
    assert "10001" in helper.exchange.await_args_list[4].args[0]["message"]
    helper.cooldown_after_verification.assert_awaited_once_with(0, code="human_verification")
    browser.navigate.assert_awaited_once_with(original_url)


def test_verification_does_not_accept_a_search_page_or_an_unrelated_product():
    data = {"blocked": None, "delivery": "New York 10001", "detail": {"asin": "B000000001", "title": "Fixture"}}
    assert "商品详情页" in module.verification_message(
        data, "10001", detail_required=True, current_url="https://www.amazon.com/s?k=fixture", requested_url="",
    )
    assert "B000000002" in module.verification_message(
        data, "10001", detail_required=True, current_url="https://www.amazon.com/dp/B000000001",
        requested_url="https://www.amazon.com/dp/B000000002",
    )


def test_verification_accepts_only_the_requested_search_with_visible_results():
    original = "https://www.amazon.com/s?k=fixture&page=2"
    result = {"delivery": "New York 10001", "cards": [{"asin": "B000000001", "title": "Fixture"}]}

    def check(url, data):
        return module.verification_message(
            data, "10001", detail_required=True, current_url=url, requested_url=original, search_url=original,
        )

    assert check(original, result) is None
    assert "原搜索结果" in check(original.replace("fixture", "unrelated"), result)
    assert "原搜索结果" in check(original.replace("page=2", "page=3"), result)
    assert "尚未显示商品结果" in check(original, {**result, "cards": []})


async def test_resume_navigation_releases_verification_response_listener():
    url = "https://www.amazon.com/dp/B000000001"
    detail = url + "?ref=fixture"
    listeners = {}
    main_frame = object()

    def remove_listener(event, callback):
        assert listeners.pop(event) is callback

    page = SimpleNamespace(url=detail, is_closed=lambda: False, main_frame=main_frame,
                           on=listeners.__setitem__, remove_listener=remove_listener)
    client = SimpleNamespace(live_desktop=True, begin_verification=Mock(return_value=0),
                             observe_retry_after=Mock())
    helper = HumanAssistance(client, "76/runs/85", "fixture")

    async def navigate(_url):
        assert "response" not in listeners

    browser = SimpleNamespace(
        page=page, verify_host=Mock(), navigate=AsyncMock(side_effect=navigate), record_navigation=Mock(),
        navigation_info={"requested_url": url},
        evaluate=AsyncMock(return_value={"page_url": detail, "detail": {"title": "Fixture"}}),
    )

    async def exchange(frame=None, **_kwargs):
        if frame["state"] == "desktop":
            listeners["response"](SimpleNamespace(
                url=detail, frame=main_frame, headers={"retry-after": "720"},
                request=SimpleNamespace(is_navigation_request=lambda: True),
            ))
            return {"action": "resume", "check_id": "check"}
        return None

    helper.exchange = AsyncMock(side_effect=exchange)
    helper.cooldown_after_verification = AsyncMock()
    assert await helper(browser, "captcha")
    client.observe_retry_after.assert_called_once_with(720)
    helper.cooldown_after_verification.assert_awaited_once_with(720, code="captcha")
    browser.navigate.assert_awaited_once_with(url)
    assert not listeners


@pytest.mark.parametrize("asin", [None, "B000000002"])
def test_verification_uses_the_rendered_detail_page_without_requiring_an_extracted_asin(asin):
    data = {
        "page_url": "https://www.amazon.com/dp/B000000001",
        "blocked": None,
        "delivery": "New York 10001",
        "detail": {"asin": asin, "title": "Fixture"},
    }
    criteria = {
        "expected_postal": "10001", "detail_required": True,
        "current_url": "https://www.amazon.com/s?k=fixture",
        "requested_url": "https://www.amazon.com/dp/B000000001",
    }
    assert module.verification_message(data, **criteria) is None
    assert "仍需要验证" in module.verification_message({**data, "blocked": "captcha"}, **criteria)
    assert "10001" in module.verification_message({**data, "delivery": "90210"}, **criteria)
    assert "美国站" in module.verification_message({**data, "page_url": "https://example.invalid/dp/B000000001"}, **criteria)


@pytest.mark.parametrize("previous_cleanup_pending", [False, True])
async def test_realtime_window_reopens_after_timeout_and_stays_open_when_verification_fails(
    monkeypatch, previous_cleanup_pending,
):
    original_sleep = module.asyncio.sleep
    first_closed = module.asyncio.Event()
    relaunched = module.asyncio.Event()
    started = []
    second_closed = module.asyncio.Event()
    rejection_seen = False
    reopen_sent = False
    rejected = Mock()

    async def relay(root, path, window, ticket):
        started.append(window)
        if window == "first":
            try:
                if previous_cleanup_pending:
                    await module.asyncio.Future()
            finally:
                first_closed.set()
            return
        assert first_closed.is_set()
        relaunched.set()
        try:
            await module.asyncio.Future()
        finally:
            second_closed.set()

    async def sleep(_seconds):
        await original_sleep(0)

    async def exchange(payload=None, **_kwargs):
        nonlocal rejection_seen, reopen_sent
        if payload["state"] != "desktop":
            return None
        if not started:
            return {"action": "desktop", "window": "first", "ticket": "first-ticket"}
        if len(started) == 1 and not reopen_sent and (first_closed.is_set() or previous_cleanup_pending):
            reopen_sent = True
            return {"action": "desktop", "window": "second", "ticket": "second-ticket"}
        if relaunched.is_set():
            if "未识别到商品详情页标题" in payload["message"]:
                assert not second_closed.is_set()
                rejection_seen = True
            return {"action": "resume", "check_id": "second" if rejection_seen else "first"}
        return None

    monkeypatch.setattr(module, "relay_display", relay)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    helper = HumanAssistance(
        SimpleNamespace(live_desktop=True, base_url="https://fixture/selection/collector/", reject_verification=rejected),
        "75/runs/80", "fixture", timeout=0,
    )
    helper.exchange = AsyncMock(side_effect=exchange)
    helper.cooldown_after_verification = AsyncMock()
    page = SimpleNamespace(url="https://www.amazon.com/dp/B000000001", is_closed=lambda: False)
    browser = SimpleNamespace(
        page=page, verify_host=Mock(),
        evaluate=AsyncMock(side_effect=[
            {"blocked": None, "detail": {"asin": None, "title": None}},
            {"blocked": None, "detail": {"asin": None, "title": "Fixture"}},
        ]),
    )

    assert await module.asyncio.wait_for(helper(browser, "captcha"), timeout=2)
    assert started == ["first", "second"]
    assert rejection_seen and second_closed.is_set()
    assert browser.evaluate.await_count == 2
    rejected.assert_called_once_with("first", "未识别到商品详情页标题。请等页面加载完成后再点击继续。")
    helper.cooldown_after_verification.assert_awaited_once_with(0, code="captcha")


@pytest.mark.parametrize(
    "path,current_url,current_block,returned_status,returned_block,returned_delivery,allow,retry_after",
    [
        ("/dp/B000000001", "https://www.amazon.com/", None, 200, None, "10001", True, 0),
        ("/s?k=fixture&page=2", "https://www.amazon.com/s?k=other&page=2", None, 200, None, "10001", True, 0),
        ("/s?k=fixture&page=2", "https://www.amazon.com/s?k=fixture&page=3", None, 200, None, "10001", True, 0),
        ("/dp/B000000001", "https://www.amazon.com/dp/B000000002", None, 200, None, "10001", True, 0),
        ("/s?k=fixture", "about:blank", None, 200, None, "10001", True, 0),
        ("/", "https://www.amazon.com/", None, 200, None, "10001", True, 0),
        ("/s?k=fixture", "https://www.amazon.com/", None, 200, "captcha", "10001", False, 0),
        ("/s?k=fixture", "https://www.amazon.com/", None, 503, None, "10001", False, 0),
        ("/s?k=fixture", "https://www.amazon.com/", None, 200, None, "90210", False, 0),
        ("/s?k=fixture", "https://www.amazon.com/s?k=other", None, 200, None, "10001", False, 720),
        ("/s?k=fixture", "https://www.amazon.com/errors/validateCaptcha", "captcha", 200, None, "10001", False, 0),
    ],
)
async def test_continue_rechecks_original_page_in_the_same_browser(
    path, current_url, current_block, returned_status, returned_block, returned_delivery, allow, retry_after,
):
    from app.plugin.module_selection.collection.schema import CollectionRequest
    from app.plugin.module_selection.collection.service import entry_url

    original = "https://www.amazon.com" + path
    request = CollectionRequest(keyword="fixture")
    target = entry_url(request) if path == "/" else original
    page = SimpleNamespace(url=current_url, is_closed=lambda: False)
    rejected = Mock()
    client = SimpleNamespace(
        live_desktop=True, begin_verification=Mock(return_value=retry_after), reject_verification=rejected,
    )
    helper = HumanAssistance(client, "75/runs/85", "fixture")
    commands = iter(({"action": "resume", "check_id": "check"}, {"action": "stop"}))

    async def exchange(payload=None, **_kwargs):
        return next(commands, None) if payload["state"] == "desktop" else None

    async def navigate(url, *, reuse_preloaded=True):
        assert url == target and reuse_preloaded is False
        page.url = url
        browser.navigation_info["http_status"] = returned_status

    helper.exchange = AsyncMock(side_effect=exchange)
    helper.cooldown_after_verification = AsyncMock()
    snapshots = [
        {
            "page_url": target, "blocked": returned_block, "delivery": returned_delivery,
            "detail": {"title": "Fixture", "asin": "B000000001"},
            "cards": [{"title": "Fixture", "asin": "B000000001"}],
        },
    ]
    if current_url.startswith("https://"):
        snapshots.insert(0, {"page_url": current_url, "blocked": current_block, "delivery": "New York 10001"})
    browser = SimpleNamespace(
        page=page, market_request=request, verify_host=Mock(), navigate=AsyncMock(side_effect=navigate),
        navigation_info={"requested_url": original},
        evaluate=AsyncMock(side_effect=snapshots),
    )
    assert await helper(browser, "captcha") is allow
    client.begin_verification.assert_called_once_with("captcha", target, current_url, 0)
    if retry_after or current_block:
        browser.navigate.assert_not_awaited()
        assert ("继续等待" if retry_after else "仍需要验证") in rejected.call_args.args[1]
    else:
        browser.navigate.assert_awaited_once_with(target, reuse_preloaded=False)
    if allow:
        rejected.assert_not_called()
        helper.cooldown_after_verification.assert_awaited_once_with(0, code="captcha")
    else:
        rejected.assert_called_once()
        helper.cooldown_after_verification.assert_not_awaited()
