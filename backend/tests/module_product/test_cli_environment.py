"""通用 CLI 维护策略转换为快麦原生开关，父进程不变。"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.infra.integration.cli_config import CliSettings


@pytest.mark.parametrize("skill,update", [(True, True), (True, False), (False, False)])
async def test_maintenance_switches_only_apply_to_child(monkeypatch, skill, update):
    monkeypatch.setenv("KUAIMAI_CLI_SKIP_SKILL_SYNC", "0")
    monkeypatch.setenv("KUAIMAI_CLI_SKIP_UPDATE_CHECK", "0")
    monkeypatch.delenv("KUAIMAI_CLI_SKIP_REGISTRY_SYNC", raising=False)
    config = CliSettings(_env_file=None, CLI_SKILL_SYNC_ENABLED=skill, CLI_UPDATE_CHECK_ENABLED=update)
    with patch.object(cli, "cli_settings", return_value=config), patch.object(cli, "executable", return_value="kuaimai-cli"), patch.object(cli.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"ok": True, "data": {}}).encode(), returncode=0)) as run:
        await cli._run_process(["auth", "status"])
    child = run.call_args.kwargs["env"]
    assert child["KUAIMAI_CLI_SKIP_SKILL_SYNC"] == str(int(not skill))
    assert child["KUAIMAI_CLI_SKIP_UPDATE_CHECK"] == str(int(not update))
    assert "KUAIMAI_CLI_SKIP_REGISTRY_SYNC" not in child
    assert cli.os.environ["KUAIMAI_CLI_SKIP_SKILL_SYNC"] == "0"
    assert cli.os.environ["KUAIMAI_CLI_SKIP_UPDATE_CHECK"] == "0"


async def test_write_failure_keeps_safe_diagnostics(monkeypatch):
    envelope = {
        "ok": False,
        "meta": {"traceId": "1234567890123456789"},
        "error": {"code": "PERMISSION_DENIED", "httpStatus": 403, "message": "权限不足，私人字段不应记录"},
        "data": {"token": "must-stay-private"},
    }
    output = SimpleNamespace(stdout=json.dumps(envelope).encode(), returncode=1)
    monkeypatch.setattr(cli, "executable", lambda: "kuaimai-cli")
    with patch.object(cli.subprocess, "run", return_value=output) as run:
        with pytest.raises(cli.CliFailure) as failure:
            await cli._run_process(["web", "call-path", "/draft"], writing=True)
    run.assert_called_once()
    assert failure.value.diagnostic == {
        "stage": "cli_failure", "reason": "权限不足", "upstream_code": "PERMISSION_DENIED",
        "http_status": 403, "trace_id": "1234567890123456789", "cli_exit_code": 1,
    }


async def test_write_with_missing_domain_is_detected_before_send(monkeypatch):
    stderr = '业务域 "订单" 未配置 URL；请执行: kuaimai-cli config set "domains.订单.url" "<业务域名>"'
    result = SimpleNamespace(stdout=b"", stderr=stderr.encode(), returncode=1)
    monkeypatch.setattr(cli, "executable", lambda: "kuaimai-cli")
    with patch.object(cli.subprocess, "run", return_value=result):
        with pytest.raises(cli.CliFailure) as failure:
            await cli._run_process(["web", "call-path", "/draft"], writing=True)
    assert failure.value.diagnostic["stage"] == "domain_unconfigured"


@pytest.mark.parametrize("update,expected", [("0", False), ("1", True)])
def test_env_file_switches_are_read(tmp_path, monkeypatch, update, expected):
    monkeypatch.delenv("CLI_SKILL_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("CLI_UPDATE_CHECK_ENABLED", raising=False)
    file = tmp_path / ".env.test"
    file.write_text(f"CLI_SKILL_SYNC_ENABLED=1\nCLI_UPDATE_CHECK_ENABLED={update}\nOTHER_SETTING=ignored\n", encoding="utf-8")
    value = CliSettings(_env_file=file)
    assert value.CLI_SKILL_SYNC_ENABLED is True
    assert value.CLI_UPDATE_CHECK_ENABLED is expected
    monkeypatch.setenv("CLI_UPDATE_CHECK_ENABLED", "1")
    assert CliSettings(_env_file=file).CLI_UPDATE_CHECK_ENABLED is True


def test_unconfigured_backend_skips_maintenance_by_default(monkeypatch):
    monkeypatch.delenv("CLI_SKILL_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("CLI_UPDATE_CHECK_ENABLED", raising=False)
    value = CliSettings(_env_file=None)
    assert value.CLI_SKILL_SYNC_ENABLED is False
    assert value.CLI_UPDATE_CHECK_ENABLED is False


@pytest.mark.parametrize("entry", ["", "CLI_SKILL_SYNC_ENABLED=\nCLI_UPDATE_CHECK_ENABLED=\n", "CLI_SKILL_SYNC_ENABLED=0\nCLI_UPDATE_CHECK_ENABLED=0\n"])
def test_missing_blank_or_zero_disables_maintenance(tmp_path, monkeypatch, entry):
    monkeypatch.delenv("CLI_SKILL_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("CLI_UPDATE_CHECK_ENABLED", raising=False)
    file = tmp_path / ".env.prod"
    file.write_text(entry, encoding="utf-8")
    value = CliSettings(_env_file=file)
    assert value.CLI_SKILL_SYNC_ENABLED is False
    assert value.CLI_UPDATE_CHECK_ENABLED is False
