import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.plugin.module_selection.collection import service
from app.plugin.module_selection.collection.crawlee_engine import PlaywrightPageBrowser


@pytest.fixture(autouse=True)
def browser_runtime_stub(monkeypatch):
    # The backend intentionally has no Playwright dependency.
    class PageTimeout(Exception):
        pass
    class PageError(Exception):
        pass
    monkeypatch.setitem(sys.modules, 'playwright.async_api', SimpleNamespace(TimeoutError=PageTimeout, Error=PageError))


def browser_fixture():
    controls = {}
    def locator(selector):
        control = controls.setdefault(selector, AsyncMock())
        control.first = control
        control.count.return_value = 0
        return control
    page = SimpleNamespace(url='https://www.amazon.com/', locator=locator, wait_for_function=AsyncMock(),
                           goto=AsyncMock(), reload=AsyncMock(), wait_for_selector=AsyncMock())
    browser = PlaywrightPageBrowser(page)
    browser.evaluate = AsyncMock(side_effect=[{'blocked': None, 'delivery': 'China'},
                                             {'blocked': None, 'delivery': 'New York 10001'}])
    return browser, controls


async def test_first_apply_not_applied_retries_once_then_verifies_header():
    from playwright.async_api import TimeoutError as PageTimeout

    browser, controls = browser_fixture()
    browser.page.wait_for_function.side_effect = [PageTimeout('No change after first click'), None]
    browser.evaluate.side_effect = [
        {'blocked': None, 'delivery': 'China'},
        {'blocked': None, 'delivery': 'China'},
        {'blocked': None, 'delivery': 'New York 10001'},
    ]
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    apply = controls['#GLUXZipUpdate input:visible,#GLUXZipUpdate button:visible']
    assert apply.click.await_count == 2
    assert all(call.kwargs == {'timeout': 10000} for call in apply.click.await_args_list)


async def test_apply_retry_stops_when_page_requires_human_verification():
    from playwright.async_api import TimeoutError as PageTimeout

    browser, controls = browser_fixture()
    browser.page.wait_for_function.side_effect = PageTimeout('Challenge appeared')
    browser.evaluate.side_effect = [
        {'blocked': None, 'delivery': 'China'},
        {'blocked': 'human_verification', 'delivery': None},
    ]
    with pytest.raises(service.CollectionBlocked) as error:
        await service.verify_delivery(browser, '10001')
    assert error.value.code == 'human_verification'
    controls['#GLUXZipUpdate input:visible,#GLUXZipUpdate button:visible'].click.assert_awaited_once()


async def test_home_uses_response_and_real_controls_when_dom_event_never_finishes(monkeypatch):
    from playwright.async_api import TimeoutError as PageTimeout

    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionRequest
    response = SimpleNamespace(status=200, headers={})
    async def goto(url, **kwargs):
        if kwargs['wait_until'] == 'domcontentloaded':
            raise PageTimeout('Document event never finishes although controls are ready')
        return response
    page = SimpleNamespace(goto=AsyncMock(side_effect=goto), wait_for_selector=AsyncMock())
    browser = SimpleNamespace(record_navigation=lambda *a: None, verify_host=lambda *a: None)
    verify = AsyncMock()
    monkeypatch.setattr(crawlee_engine, 'verify_delivery', verify)
    monkeypatch.setattr(crawlee_engine.asyncio, 'sleep', AsyncMock())
    await crawlee_engine.initialize_market(page, CollectionRequest(keyword='fixture'), browser)
    assert page.goto.await_count == 1
    page.wait_for_selector.assert_awaited_once()
    verify.assert_awaited_once_with(browser, '10001')


async def test_visible_postal_controls_verify_final_market_without_extra_reload():
    browser, controls = browser_fixture()
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    controls['#GLUXZipUpdateInput:visible'].fill.assert_awaited_once_with('10001', timeout=15000)
    browser.page.goto.assert_not_awaited()
    browser.page.reload.assert_not_awaited()


async def test_search_with_correct_delivery_never_opens_home():
    browser, _ = browser_fixture()
    browser.page.url = 'https://www.amazon.com/s?k=fixture'
    browser.evaluate.side_effect = [{'blocked': None, 'delivery': 'New York 10001'}]
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    browser.page.goto.assert_not_awaited()


async def test_submitted_location_with_stale_header_reloads_once():
    from playwright.async_api import TimeoutError as PageTimeout
    browser, controls = browser_fixture()
    browser.page.reload.return_value = SimpleNamespace(status=200, headers={})
    browser.page.wait_for_function.side_effect = [None, PageTimeout('Stale header'), None]
    browser.evaluate.side_effect = [
        {'blocked': None, 'delivery': 'China'},
        {'blocked': None, 'delivery': 'New York 10001'},
        {'blocked': None, 'delivery': 'New York 10001'},
    ]
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    browser.page.reload.assert_awaited_once_with(wait_until='commit', timeout=30000)
    controls['#GLUXZipUpdate input:visible,#GLUXZipUpdate button:visible'].click.assert_awaited_once()


async def test_wrong_search_delivery_uses_home_only_then_returns(monkeypatch):
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionRequest
    browser, _ = browser_fixture()
    original = 'https://www.amazon.com/s?k=fixture&page=2'
    browser.page.url = original
    browser.market_request = CollectionRequest(keyword='fixture', start_page=2)
    home = AsyncMock()
    browser.navigate = AsyncMock()
    monkeypatch.setattr(crawlee_engine, 'initialize_market', home)
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    home.assert_awaited_once_with(browser.page, browser.market_request, browser=browser)
    browser.navigate.assert_awaited_once_with(original)


async def test_search_challenge_never_enters_home_fallback(monkeypatch):
    from app.plugin.module_selection.collection import crawlee_engine
    browser, _ = browser_fixture()
    browser.page.url = 'https://www.amazon.com/s?k=fixture'
    browser.evaluate.side_effect = [{'blocked': 'captcha', 'delivery': 'New York 10001'}]
    home = AsyncMock()
    monkeypatch.setattr(crawlee_engine, 'initialize_market', home)
    with pytest.raises(service.CollectionBlocked) as error:
        await service.verify_delivery(browser, '10001')
    assert error.value.code == 'captcha'
    home.assert_not_awaited()


async def test_home_alias_does_not_recursively_reenter_home_fallback(monkeypatch):
    from app.plugin.module_selection.collection import crawlee_engine
    browser, controls = browser_fixture()
    browser.page.url = 'https://www.amazon.com/ref=home'
    home = AsyncMock()
    monkeypatch.setattr(crawlee_engine, 'initialize_market', home)
    assert await service.verify_delivery(browser, '10001') == 'New York 10001'
    home.assert_not_awaited()
    controls['#GLUXZipUpdateInput:visible'].fill.assert_awaited_once_with('10001', timeout=15000)


@pytest.mark.parametrize('url', ['https://www.amazon.com/s?k=fixture&page=2', 'https://www.amazon.com/dp/A000000001'])
async def test_loaded_content_is_used_without_waiting_for_document_event(url):
    from playwright.async_api import Error
    async def goto(target, **kwargs):
        if kwargs['wait_until'] == 'domcontentloaded':
            raise Error('Document event never finishes')
        return SimpleNamespace(status=200, headers={}, request=None)
    page = SimpleNamespace(url=url, goto=AsyncMock(side_effect=goto), wait_for_selector=AsyncMock())
    await PlaywrightPageBrowser(page).navigate(url)
    page.wait_for_selector.assert_awaited_once()


@pytest.mark.parametrize(("handler_started", "expected"), [(False, "navigation_timeout"), (True, "collection_failed")])
async def test_navigation_failure_keeps_page_when_crawlee_error_context_has_none(monkeypatch, handler_started, expected):
    from app.plugin.infra.crawler import engine
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionRequest
    page = SimpleNamespace(wait_for_selector=AsyncMock(side_effect=TimeoutError()))
    capture = AsyncMock(return_value='fixture-navigation')
    monkeypatch.setattr(crawlee_engine, 'capture_failure', capture)
    monkeypatch.setattr(crawlee_engine, 'configured_session', lambda: None)
    async def run(url, handle, **kwargs):
        await kwargs['prepare'](SimpleNamespace(page=page))
        if handler_started:
            with pytest.raises(TimeoutError):
                await handle(SimpleNamespace(page=page))
        return await kwargs['on_error'](SimpleNamespace(), TimeoutError())
    monkeypatch.setattr(engine, 'run_browser_job', run)
    result = await crawlee_engine.collect_with_crawlee(CollectionRequest(keyword='fixture'))
    assert result.status == 'failed' and result.issues[0].code == expected
    assert capture.await_args.args[0].page is page


async def test_reopened_timeout_leaves_browser_available_for_manual_diagnosis(monkeypatch):
    from playwright.async_api import TimeoutError as NavigationTimeout
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionRequest

    url = "https://www.amazon.com/s?k=fixture"
    reference = "task-1/run-2/20261217T140000-123456abcdef"
    page = SimpleNamespace(url="chrome-error://chromewebdata/", is_closed=lambda: False)
    progress = SimpleNamespace(reopen={"code": "navigation_timeout", "url": url}, data={})
    assistance = AsyncMock(return_value=False)
    assistance.live_desktop = True
    capture = AsyncMock(return_value=reference)

    async def run(target, handle, **kwargs):
        assert target == url and kwargs["wait_for_operator"]
        return await kwargs["on_error"](SimpleNamespace(page=page, response=None), NavigationTimeout())

    monkeypatch.setattr(crawlee_engine, "run_retained_browser", run)
    monkeypatch.setattr(crawlee_engine, "configured_session", lambda: None)
    monkeypatch.setattr(crawlee_engine, "capture_failure", capture)
    marker = crawlee_engine.CURRENT_CHECKPOINT.set(progress)
    operator = crawlee_engine.CURRENT_ASSISTANCE.set(assistance)
    try:
        with pytest.raises(service.CollectionBlocked, match="原批次仍等待人工验证"):
            await crawlee_engine.collect_with_crawlee(CollectionRequest(keyword="fixture"))
    finally:
        crawlee_engine.CURRENT_ASSISTANCE.reset(operator)
        crawlee_engine.CURRENT_CHECKPOINT.reset(marker)
    assert progress.data["diagnostic_ref"] == reference
    assert assistance.await_args.args[0].page is page
    assert assistance.await_args.args[1] == "navigation_timeout"


async def test_postal_controls_do_not_treat_checkpoint_as_market_success():
    browser, _ = browser_fixture()
    browser.evaluate.side_effect = [{'blocked': None, 'delivery': 'China'},
                                   {'blocked': 'human_verification', 'delivery': 'New York 10001'}]
    with pytest.raises(service.CollectionBlocked) as error:
        await service.verify_delivery(browser, '10001')
    assert error.value.code == 'human_verification'


async def test_native_control_timeout_keeps_explicit_market_failure():
    from playwright.async_api import TimeoutError as PageTimeout
    browser, _ = browser_fixture()
    browser.evaluate = AsyncMock(return_value={'blocked': None, 'delivery': 'China'})
    browser.page.reload.return_value = SimpleNamespace(status=200, headers={})
    browser.page.wait_for_function.side_effect = PageTimeout('fixture timeout')
    with pytest.raises(service.CollectionBlocked) as error:
        await service.verify_delivery(browser, '10001')
    assert error.value.code == 'delivery_unverified'


async def test_read_only_snapshot_waits_for_navigation_then_retries_once():
    from playwright.async_api import Error
    page = SimpleNamespace(evaluate=AsyncMock(side_effect=[Error('Execution context was destroyed'), {'blocked': None}]),
                           is_closed=lambda: False, wait_for_load_state=AsyncMock(), wait_for_selector=AsyncMock())
    browser = PlaywrightPageBrowser(page)
    assert await browser.evaluate(service.EXTRACT) == {'blocked': None}
    assert page.evaluate.await_count == 2
    page.wait_for_load_state.assert_awaited_once()


async def test_navigation_race_never_replays_side_effect_expression():
    from playwright.async_api import Error
    page = SimpleNamespace(evaluate=AsyncMock(side_effect=Error('Execution context was destroyed')))
    with pytest.raises(RuntimeError):
        await PlaywrightPageBrowser(page).evaluate("document.querySelector('button').click()")
    assert page.evaluate.await_count == 1
