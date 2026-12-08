import asyncio
import getpass
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from app.plugin.module_selection.collection import launcher


def launch_args(tmp_path, *flags):
    browser = tmp_path / "browser.exe"
    browser.touch()
    return launcher.parser().parse_args([
        "--browser", str(browser), "--output-dir", str(tmp_path / "batches"),
        "--logs-dir", str(tmp_path / "logs"), *flags,
    ])


def test_connection_check_only_reads_tasks(monkeypatch):
    requests = []
    client_type = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"items": []}})

    monkeypatch.setattr(launcher.httpx, "AsyncClient", lambda **kwargs: client_type(
        **kwargs, transport=httpx.MockTransport(respond),
    ))
    asyncio.run(launcher.check_connection("https://fixture.invalid/api/v1", "fixture-secret"))
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/v1/selection/research-task/list"
    assert requests[0].headers["authorization"] == "Bearer fixture-secret"


def test_check_does_not_start_worker_or_create_logs(tmp_path, monkeypatch):
    check, run = AsyncMock(), AsyncMock()
    monkeypatch.setattr(launcher, "check_connection", check)
    monkeypatch.setattr(launcher.worker, "run", run)
    args = launch_args(tmp_path, "--check")
    assert asyncio.run(launcher.launch(args, "http://127.0.0.1:8002/api/v1", "fixture-secret")) == 0
    check.assert_awaited_once()
    run.assert_not_called()
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("failed", [False, True])
def test_launch_restores_environment_and_keeps_secret_out_of_logs(tmp_path, monkeypatch, capsys, failed):
    monkeypatch.setenv("SELECTION_API_URL", "https://previous.invalid")
    monkeypatch.delenv("SELECTION_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(launcher, "check_connection", AsyncMock())

    async def run(args):
        assert os.environ["SELECTION_API_URL"] == "http://127.0.0.1:8002/api/v1"
        assert os.environ["SELECTION_ACCESS_TOKEN"] == "fixture-secret"
        print("fixture batch status")
        if failed:
            raise RuntimeError("fixture upload failed")
        return 0

    monkeypatch.setattr(launcher.worker, "run", run)
    action = launcher.launch(launch_args(tmp_path, "--once"), "http://127.0.0.1:8002/api/v1/", "fixture-secret")
    if failed:
        with pytest.raises(RuntimeError, match="upload failed"):
            asyncio.run(action)
    else:
        assert asyncio.run(action) == 0
    assert os.environ["SELECTION_API_URL"] == "https://previous.invalid"
    assert "SELECTION_ACCESS_TOKEN" not in os.environ
    log, = (tmp_path / "logs").glob("*.log")
    assert "fixture batch status" in log.read_text(encoding="utf-8")
    assert "fixture-secret" not in log.read_text(encoding="utf-8") + capsys.readouterr().out


@pytest.mark.parametrize("root", ["http://remote.invalid/api/v1", "https://user:pass@fixture.invalid", "https://fixture.invalid?token=value"])
def test_invalid_url_prevents_authentication_and_job_claim(tmp_path, monkeypatch, root):
    check, run = AsyncMock(), AsyncMock()
    monkeypatch.setattr(launcher, "check_connection", check)
    monkeypatch.setattr(launcher.worker, "run", run)
    with pytest.raises(ValueError):
        asyncio.run(launcher.launch(launch_args(tmp_path, "--once"), root, "fixture-secret"))
    check.assert_not_called()
    run.assert_not_called()


def test_denied_preflight_does_not_claim_job(tmp_path, monkeypatch):
    error = httpx.HTTPStatusError("fixture denied", request=httpx.Request("GET", "https://fixture.invalid"),
                                  response=httpx.Response(401))
    monkeypatch.setattr(launcher, "check_connection", AsyncMock(side_effect=error))
    run = AsyncMock()
    monkeypatch.setattr(launcher.worker, "run", run)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(launcher.launch(launch_args(tmp_path, "--once"), "https://fixture.invalid", "fixture-secret"))
    run.assert_not_called()
    assert not (tmp_path / "logs").exists()


def test_interactive_defaults_and_hidden_token_are_passed_without_persisting(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["launcher"])
    monkeypatch.delenv("SELECTION_API_URL", raising=False)
    monkeypatch.delenv("SELECTION_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: "Bearer fixture-secret")
    launch = AsyncMock(return_value=0)
    monkeypatch.setattr(launcher, "launch", launch)
    assert launcher.main() == 0
    args, root, token = launch.call_args.args
    assert args.once
    assert root == launcher.DEFAULT_API_URL
    assert token == "fixture-secret"
    assert "SELECTION_ACCESS_TOKEN" not in os.environ
    assert "fixture-secret" not in capsys.readouterr().out


def test_no_echo_fallback_when_terminal_cannot_hide_token(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["launcher", "--once", "--api-url", "https://fixture.invalid"])
    monkeypatch.delenv("SELECTION_ACCESS_TOKEN", raising=False)

    def unavailable(prompt):
        import warnings
        warnings.warn("fixture cannot hide", getpass.GetPassWarning, stacklevel=2)
        pytest.fail("Hidden input warning must stop fallback")

    monkeypatch.setattr(launcher.getpass, "getpass", unavailable)
    launch = AsyncMock()
    monkeypatch.setattr(launcher, "launch", launch)
    assert launcher.main() == 1
    launch.assert_not_called()
    assert "无法隐藏输入" in capsys.readouterr().out
