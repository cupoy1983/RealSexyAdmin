import json
from app.plugin.infra.crawler.diagnostics import exception_facts


def test_exception_chain_only_keeps_safe_facts():
    original = RuntimeError('net::ERR_CONNECTION_RESET https://fixture.invalid/?token=private-fixture')
    wrapped = ValueError('private-account-fixture')
    wrapped.__cause__ = original
    result = exception_facts(wrapped)
    assert result['exception_chain'] == ['ValueError', 'RuntimeError']
    assert result['network_code'] == 'ERR_CONNECTION_RESET'
    assert 'private' not in json.dumps(result)


def test_closed_browser_is_not_mislabelled_as_oom_and_cycles_are_bounded():
    error = RuntimeError('Target page, context or browser has been closed')
    error.__cause__ = error
    result = exception_facts(error)
    assert result['browser_failure'] == 'browser_closed'
    assert result['exception_chain'] == ['RuntimeError']
    assert 'oom' not in json.dumps(result)


async def test_shared_capture_preserves_facts_without_error_text(tmp_path):
    from app.plugin.infra.crawler.diagnostics import capture_diagnostic
    error = RuntimeError('net::ERR_CONNECTION_RESET https://fixture.invalid/?token=private-fixture')
    identifier = await capture_diagnostic(None, tmp_path, 'network_error', error=error)
    result = json.loads((tmp_path / identifier / 'reason.json').read_text())
    assert result['network_code'] == 'ERR_CONNECTION_RESET'
    assert 'private-fixture' not in json.dumps(result)
