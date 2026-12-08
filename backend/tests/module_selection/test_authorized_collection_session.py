import pytest

from app.plugin.module_selection.collection.authorized_session import AuthorizedCollectionSession
from app.plugin.module_selection.collection.service import CollectionBlocked


def session(tmp_path):
    return AuthorizedCollectionSession(tmp_path / 'auth', 'default-amazon', tmp_path / 'health')


def test_authorization_is_read_only_even_when_collection_saves_or_discards(tmp_path):
    value = session(tmp_path)
    state = {'cookies': [{'name': 'test', 'value': 'fixture', 'domain': '.amazon.com', 'path': '/'}], 'origins': []}
    value.store.save_verified(state)
    before = value.store.path.read_bytes()
    assert value.load() == state
    value.save({'cookies': [], 'origins': []})
    value.discard()
    assert value.store.path.read_bytes() == before


def test_expired_authorization_is_retained_but_collection_is_blocked(tmp_path):
    value = session(tmp_path)
    value.store.clock = lambda: 1
    value.store.save_verified({'cookies': [{'name': 'test', 'value': 'fixture', 'domain': '.amazon.com'}]})
    value.store.clock = lambda: 50000
    with pytest.raises(CollectionBlocked):
        value.load()
    assert value.store.path.exists()


def test_version_bound_failure_blocks_use_of_saved_state(tmp_path):
    value = session(tmp_path)
    value.store.save_verified({'cookies': [{'name': 'test', 'value': 'fixture', 'domain': '.amazon.com'}]})
    _, metadata = value.store.load_record()
    value.health.report(value.store.scope, metadata['version'], 'verification_required', 'captcha')
    with pytest.raises(CollectionBlocked) as error:
        value.load()
    assert error.value.code == 'captcha'


async def test_crawlee_receives_authorization_without_loading_guest_store(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock, AsyncMock
    from app.plugin.infra.crawler import engine
    from app.plugin.module_selection.collection import crawlee_engine
    from app.plugin.module_selection.collection.schema import CollectionRequest, CollectionResult
    value = session(tmp_path)
    value.store.save_verified({'cookies': [{'name': 'test', 'value': 'fixture', 'domain': '.amazon.com'}]})
    monkeypatch.setenv('SELECTION_AMAZON_SESSION_NAME', 'default-amazon')
    monkeypatch.setenv('SELECTION_AUTH_DIR', str(tmp_path / 'auth'))
    monkeypatch.setenv('COLLECTOR_SESSION_HEALTH_DIR', str(tmp_path / 'health'))
    guest = SimpleNamespace(load=Mock(side_effect=AssertionError('Guest state must not be used')))
    marker = crawlee_engine.CURRENT_SESSION.set(guest)
    request = CollectionRequest(keyword='fixture')
    async def run(url, handle, **kwargs):
        assert '/s?' in url
        page = SimpleNamespace(goto=AsyncMock())
        await kwargs['prepare'](SimpleNamespace(page=page))
        page.goto.assert_not_awaited()
        assert kwargs['options'].navigation_wait_until == 'commit'
        assert kwargs['options'].navigation_timeout_seconds == 60
        assert kwargs['options'].storage_state['cookies'][0]['value'] == 'fixture'
        return CollectionResult(request=request)
    monkeypatch.setattr(engine, 'run_browser_job', run)
    try:
        await crawlee_engine.collect_with_crawlee(request)
    finally:
        crawlee_engine.CURRENT_SESSION.reset(marker)


def test_unknown_session_is_not_reported_as_logged_out(tmp_path):
    value = session(tmp_path)
    value.store.save_verified({'cookies': [{'name': 'test', 'value': 'fixture', 'domain': '.amazon.com'}]})
    _, metadata = value.store.load_record()
    value.health.report(value.store.scope, metadata['version'], 'unknown', 'unrecognized_page')
    with pytest.raises(CollectionBlocked) as error:
        value.load()
    assert error.value.code == 'session_unverified'


async def test_missing_selected_authorization_never_falls_back_or_opens_browser(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.plugin.infra.crawler import engine
    from app.plugin.module_selection.collection.crawlee_engine import collect_with_crawlee
    from app.plugin.module_selection.collection.schema import CollectionRequest
    monkeypatch.setenv('SELECTION_AMAZON_SESSION_NAME', 'default-amazon')
    monkeypatch.setenv('SELECTION_AUTH_DIR', str(tmp_path / 'missing'))
    run = AsyncMock()
    monkeypatch.setattr(engine, 'run_browser_job', run)
    result = await collect_with_crawlee(CollectionRequest(keyword='fixture'))
    assert result.status == 'blocked'
    assert result.issues[0].code == 'login_required'
    run.assert_not_awaited()
