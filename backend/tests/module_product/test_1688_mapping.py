"""1688 映射计划、CLI 传输与接口校验；不连接快麦或真实数据库。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from app.core.exceptions import CustomException
from app.plugin.infra.integration import kuaimai_cli as cli
from app.plugin.module_product.mapping.schema import PrepareSchema, SelectionSchema
from app.plugin.module_product.mapping.service import binding_plan, public_row


def choice(mode="keep", code="TEST001-01"):
    return SelectionSchema(spec_id="spec-a", sku_outer_id=code, mode=mode)


def record(**extra):
    return {"id": 2**53 + 1, "productId": 12345, "specId": "spec-a", **extra}


def test_source_normalizes_and_rejects_other_hosts():
    assert PrepareSchema(item_id=1, source="https://detail.1688.com/offer/12345.html?x=1").source == "12345"
    assert PrepareSchema(item_id=1, source="0012345").source == "12345"
    for source in ["https://detail.1688.com.attacker.test/offer/123.html", "file:///offer/1.html", "0", "9" * 30]:
        with pytest.raises(ValidationError):
            PrepareSchema(item_id=1, source=source)


def test_preserve_and_replace_are_distinct_and_noop_is_idempotent():
    existing = [record(outerId="OTHER001", skuOuterId="OTHER001-01")]
    allowed = {"TEST001-01"}
    assert binding_plan([record()], existing, [choice()], allowed)[1][0]["action"] == 1
    assert binding_plan([record()], existing, [choice("replace")], allowed)[1][0]["action"] == 2
    same = [record(outerId="TEST001", skuOuterId="TEST001-01")]
    assert binding_plan([record()], same, [choice()], allowed) == ([], [])
    assert binding_plan([record()], [record()], [choice()], allowed)[1][0]["action"] == 0


def test_rejects_foreign_and_duplicate_sku_selection():
    with pytest.raises(CustomException):
        binding_plan([record()], [], [choice(code="FOREIGN-01")], {"TEST001-01"})
    with pytest.raises(CustomException):
        binding_plan([record()], [], [choice(), choice()], {"TEST001-01"})


def test_browser_ids_remain_exact_and_internal_identity_is_not_exposed():
    row = public_row(record(companyId=999, creatorId=111, purchaseUserId=222))
    assert row["id"] == str(2**53 + 1)
    assert not {"companyId", "creatorId", "purchaseUserId"} & row.keys()


class Cache:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, key):
        self.values.pop(key, None)

    async def eval(self, script, key_count, key, token):
        if self.values.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


async def test_transport_preserves_argument_boundaries_and_marks_bind_as_writing():
    with patch.object(cli, "_run", AsyncMock(return_value={"suc": True, "result": 1, "data": {"code": "success"}})) as run:
        await cli.call(cli.BIND, [{"outerIds": ["TEST001-01"]}])
    assert run.call_args.kwargs["writing"] is True
    assert json.loads(run.call_args.args[0][-1]) == [{"outerIds": ["TEST001-01"]}]


async def test_transport_rejects_business_failure():
    with patch.object(cli, "_run", AsyncMock(return_value={"suc": False, "result": 0})):
        with pytest.raises(CustomException):
            await cli.call(cli.PAGE, {})


async def test_mapping_query_success_without_optional_suc_flag():
    # 真实采购映射查询返回 result=1 与分页 data，不包含 schema 声明的 suc。
    with patch.object(cli, "_run", AsyncMock(return_value={
        "result": 1, "data": {"current": 1, "records": [], "size": 50, "total": 0},
    })):
        assert (await cli.call(cli.PAGE, {}))["records"] == []


async def test_explicit_failure_flag_overrides_success_result():
    with patch.object(cli, "_run", AsyncMock(return_value={"result": 1, "suc": False, "data": {}})):
        with pytest.raises(CustomException):
            await cli.call(cli.PAGE, {})


async def test_platform_collection_purchase_permission_is_actionable():
    with patch.object(cli, "_run", AsyncMock(return_value={
        "result": 3, "message": "查询平台商品失败，由于权限受限，你不能获取该商品的信息。",
    })):
        with pytest.raises(CustomException, match="购买并开通"):
            await cli.call(cli.FETCH, {})


async def test_cli_parses_only_stdout_and_never_uses_shell(monkeypatch):
    monkeypatch.setenv("KUAIMAI_CLI_SKIP_SKILL_SYNC", "0")
    from app.plugin.infra.integration.cli_config import CliSettings
    monkeypatch.setattr(cli, "cli_settings", lambda: CliSettings(_env_file=None, CLI_SKILL_SYNC_ENABLED=False, CLI_UPDATE_CHECK_ENABLED=False))
    output = {"ok": True, "data": {"system": {"logged_in": True}}}
    with (
        patch.object(cli, "executable", return_value="kuaimai-cli"),
        patch.object(cli.subprocess, "run", return_value=SimpleNamespace(
            stdout=json.dumps(output).encode(), stderr=b"upgrade notice", returncode=0,
        )) as run,
    ):
        assert await cli.status() == {"system_logged_in": True}
    assert run.call_args.args[0] == ["kuaimai-cli", "auth", "status", "--output", "json"]
    assert "shell" not in run.call_args.kwargs
    assert run.call_args.kwargs["env"]["KUAIMAI_CLI_SKIP_SKILL_SYNC"] == "1"
    assert cli.os.environ["KUAIMAI_CLI_SKIP_SKILL_SYNC"] == "0"


def test_mapping_routes_registered(test_client, auth_headers):
    # 参数缺失应被验证层拦下，不能触达 CLI。
    for path in ["preflight"]:
        response = test_client.post(f"/product/mapping/1688/{path}", json={}, headers=auth_headers)
        assert response.status_code == 422, response.text
    response = test_client.get("/product/mapping/1688/current/0", headers=auth_headers)
    assert response.status_code == 422, response.text
