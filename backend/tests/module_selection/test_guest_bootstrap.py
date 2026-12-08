from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.plugin.infra.crawler.session import GuestSessionStore
from app.plugin.module_selection.collection import guest_bootstrap
from app.plugin.module_selection.collection.schema import CollectionRequest
from app.plugin.module_selection.collection.service import CollectionBlocked


@pytest.mark.parametrize('signed', [False, True])
async def test_bootstrap_only_exports_proven_guest_and_always_closes(tmp_path, monkeypatch, signed):
    page = SimpleNamespace(wait_for_selector=AsyncMock(), evaluate=AsyncMock(return_value={
        'present': True, 'signed': signed, 'signout': signed}), context=SimpleNamespace(
        storage_state=AsyncMock(return_value={'cookies': [{'name': 'fixture', 'value': 'fixture', 'domain': '.amazon.com'}], 'origins': []})))
    manager = SimpleNamespace(start_native=AsyncMock(), close=AsyncMock(), context=SimpleNamespace(pages=[page]))
    monkeypatch.setattr(guest_bootstrap, 'NativeLoginManager', lambda sites, directory: manager)
    monkeypatch.setattr(guest_bootstrap, 'verify_delivery', AsyncMock(return_value='New York 10001'))
    store = GuestSessionStore(tmp_path/'guest.json', 'fixture', {'amazon.com'})
    if signed:
        with pytest.raises(CollectionBlocked):
            await guest_bootstrap.bootstrap_guest(CollectionRequest(keyword='fixture'), store)
        assert not store.path.exists()
        page.context.storage_state.assert_not_awaited()
    else:
        state = await guest_bootstrap.bootstrap_guest(CollectionRequest(keyword='fixture'), store)
        assert state['cookies'][0]['name'] == 'fixture' and state['origins'] == []
    manager.close.assert_awaited_once()
    manager.start_native.assert_awaited_once_with('amazon', 'guest-bootstrap')


async def test_cached_guest_does_not_start_preparation_browser(tmp_path, monkeypatch):
    from app.plugin.infra.crawler import engine
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionResult
    monkeypatch.setenv('SELECTION_AMAZON_SESSION_NAME', '')
    monkeypatch.setenv('SELECTION_GUEST_BOOTSTRAP', 'native')
    store = GuestSessionStore(tmp_path/'guest.json', 'fixture', {'amazon.com'})
    store.save({'cookies': [{'name': 'fixture', 'value': 'fixture', 'domain': 'amazon.com'}]})
    prepare = AsyncMock(side_effect=AssertionError('Cached guest must not open preparation browser'))
    monkeypatch.setattr(guest_bootstrap, 'bootstrap_guest', prepare)
    request = CollectionRequest(keyword='fixture')
    async def run(*args, **kwargs):
        assert kwargs['options'].storage_state['cookies'][0]['name'] == 'fixture'
        return CollectionResult(request=request)
    monkeypatch.setattr(engine, 'run_browser_job', run)
    token = crawlee_engine.CURRENT_SESSION.set(store)
    try:
        await crawlee_engine.collect_with_crawlee(request)
    finally:
        crawlee_engine.CURRENT_SESSION.reset(token)
    prepare.assert_not_awaited()


async def test_browser_death_keeps_result_without_reading_closed_context(monkeypatch):
    from unittest.mock import Mock
    from app.plugin.infra.crawler import engine
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionResult, CollectionIssue
    monkeypatch.setenv('SELECTION_AMAZON_SESSION_NAME', '')
    store = SimpleNamespace(load=Mock(return_value={'cookies': [], 'origins': []}), save=Mock(), discard=Mock())
    page = SimpleNamespace(wait_for_selector=AsyncMock(), context=SimpleNamespace(storage_state=AsyncMock(side_effect=AssertionError('Closed browser'))))
    request = CollectionRequest(keyword='fixture')
    expected = CollectionResult(request=request, status='partial', issues=[CollectionIssue(stage='detail',code='browser_closed',message='fixture')])
    monkeypatch.setattr(crawlee_engine, 'collect', AsyncMock(return_value=expected))
    async def run(url, handle, **kwargs):
        return await handle(SimpleNamespace(page=page, response=None))
    monkeypatch.setattr(engine, 'run_browser_job', run)
    token = crawlee_engine.CURRENT_SESSION.set(store)
    try:
        assert (await crawlee_engine.collect_with_crawlee(request)).status == 'partial'
    finally:
        crawlee_engine.CURRENT_SESSION.reset(token)
    store.save.assert_not_called()
    store.discard.assert_not_called()
    page.context.storage_state.assert_not_awaited()
