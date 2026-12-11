import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.plugin.infra.integration import dingtalk_ai_notifications as notifications
from app.plugin.infra.integration import dingtalk_client
from app.plugin.module_product.dianxiaomi import listing
from app.plugin.module_selection.collector import rotation
from app.plugin.module_selection.deploy import database_backup_alert
from app.plugin.module_selection.research import assistance_notification


async def test_all_ai_notifications_share_existing_oa_environment(tmp_path, monkeypatch):
    (tmp_path / ".env.ai-group-test").write_text(f"{notifications.GROUP_ENV}='first-group'\n", encoding="utf-8")
    monkeypatch.setattr(notifications, "ENV_DIR", tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "ai-group-test")
    monkeypatch.delenv(notifications.GROUP_ENV)
    monkeypatch.setattr(notifications, "settings", SimpleNamespace(
        DINGTALK_APP_KEY="fixture-app", DINGTALK_APP_SECRET="fixture-secret",
    ))

    async def request(method, url, label, **kwargs):
        if url.endswith("/accessToken"):
            return {"accessToken": "fixture-token"}
        assert url.endswith("/groupMessages/send")
        return {"processQueryKey": "fixture-receipt"}

    send = AsyncMock(side_effect=request)
    monkeypatch.setattr(dingtalk_client, "request_json", send)
    cache = AsyncMock()
    cache.set.return_value = True
    cache.exists.return_value = 0
    cache.zscore.return_value = 1
    lock = AsyncMock()
    lock.acquire.return_value = True
    cache.lock = MagicMock(return_value=lock)
    now = time.time()
    cache.get.return_value = json.dumps({"code": "captcha", "received_at": now, "deadline": now + 180})

    await assistance_notification.notify_verification(cache, "frame", 1, 2)
    await assistance_notification.notify_batch_issues(cache, 1, 2, SimpleNamespace(status="failed", issues=[], products=[]))
    await database_backup_alert.main()
    await rotation.notify_rotation_failure(cache, "fixture-worker", "fixture-stage", "fixture failure")
    monkeypatch.setenv(notifications.GROUP_ENV, "updated-group")
    await listing.notify_fallback_switch(cache, "主模型超时")

    calls = [call.kwargs["json"] for call in send.await_args_list]
    assert calls[::2] == [{"appKey": "fixture-app", "appSecret": "fixture-secret"}] * 5
    messages = calls[1::2]
    assert [msg["openConversationId"] for msg in messages] == ["first-group"] * 4 + ["updated-group"]
    assert all(msg["robotCode"] == "fixture-app" for msg in messages)
    for msg, expected in zip(messages, ("需要人工验证", "选品采集异常", "数据库备份失败", "凭据轮换失败", "切换到备用模型"), strict=True):
        assert expected in json.loads(msg["msgParam"])["content"]


async def test_missing_config_disables_optional_notice_and_rejects_backup_alert(monkeypatch):
    monkeypatch.setenv(notifications.GROUP_ENV, "")
    send = AsyncMock()
    monkeypatch.setattr(dingtalk_client, "request_json", send)
    assert notifications.load_ai_notification_config() is None
    await listing.notify_fallback_switch(None, "主模型超时")
    with pytest.raises(ValueError, match="未设置"):
        await database_backup_alert.main()

    monkeypatch.setenv(notifications.GROUP_ENV, "fixture-group")
    monkeypatch.setattr(notifications, "settings", SimpleNamespace(DINGTALK_APP_KEY="fixture-app", DINGTALK_APP_SECRET=""))
    await listing.notify_fallback_switch(None, "主模型超时")
    with pytest.raises(ValueError, match="缺少现有钉钉应用凭据"):
        await database_backup_alert.main()
    send.assert_not_awaited()
