import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.database import async_db_session
from app.plugin.module_order import group_commands as bot
from app.plugin.module_order import group_stream, monitor, notification
from app.plugin.module_order.model import OrderActionModel, OrderConfigModel
from tests.module_order.test_recovery import seed

NOW = datetime(2026, 12, 16, 2)


@pytest.fixture
def message(monkeypatch):
    config = notification.NoticeSettings(_env_file=None, ORDER_DINGTALK_STREAM_ENABLED=True,
        ORDER_DINGTALK_NOTIFY_ENABLED=True, ORDER_DINGTALK_CORP_ID="demo-corp",
        DINGTALK_ORDER_PROCESSING_CONVERSATION_ID="cidTest")
    monkeypatch.setenv("DINGTALK_AI_NOTIFICATION_CONVERSATION_ID", "cidSystem")
    monkeypatch.setattr(bot.settings, "DINGTALK_APP_SECRET", "fixture-secret")
    for module in (bot, group_stream, notification, monitor):
        monkeypatch.setattr(module, "notice_settings", lambda: config)
        monkeypatch.setattr(module, "utcnow", lambda: NOW, raising=False)
    monkeypatch.setattr(bot.settings, "DINGTALK_APP_KEY", "demo-bot")
    return {"conversationId": "cidTest", "conversationType": "2", "isInAtList": True, "msgtype": "text",
            "msgId": "demo", "createAt": int(NOW.replace(tzinfo=UTC).timestamp() * 1000),
            "senderStaffId": "fixture-member", "senderCorpId": "demo-corp", "robotCode": "demo-bot",
            "text": {"content": " 重新处理 123 "}}


@pytest.mark.parametrize("invalid", [
    {"conversationId": "cidSystem"}, {"conversationType": "1"}, {"senderCorpId": "another"},
    {"robotCode": "other"}, {"msgtype": "image"}, {"isInAtList": False}, {"createAt": 0},
    {"text": {"content": "退款 123"}}, {"text": {"content": "重新处理 123 456"}},
    {"text": {"content": "回填采购单号 123 990099"}}, {"text": {"content": "重新处理 123\n付款 123"}},
])
def test_scope(message, invalid):
    assert not bot.parse({**message, **invalid}, "cidTest", NOW)


def substitute_db(db, monkeypatch):
    @asynccontextmanager
    async def session():
        yield SimpleNamespace(begin=db.begin_nested, get=db.get, scalars=db.scalars,
                              execute=db.execute, scalar=db.scalar, add=db.add, begin_nested=db.begin_nested,
                              flush=db.flush)

    for module in (bot, group_stream, monitor):
        monkeypatch.setattr(module, "async_db_session", session)


async def bind(db):
    user = bot.UserModel(username="demo-chat", password="fixture", name="demo")
    db.add(user)
    await db.flush()
    db.add(bot.Binding(system_type="dingtalk", oa_user_id=user.id, external_user_id="fixture-member"))
    await db.flush()
    return user


@pytest.mark.parametrize("mode", ["retry", "disabled", "unbound", "stopped", "switched", "expired", "retired_fill"])
def test_stream_to_local_order(test_client, message, monkeypatch, mode):
    async def run():
        async with async_db_session() as db:
            substitute_db(db, monkeypatch)
            row = await seed(db)
            row.sid, row.state = "123", "paused"
            config = await db.get(OrderConfigModel, 1)
            if mode == "switched":
                config.auto_purchase_enabled = False
            user = await bind(db) if mode != "unbound" else None
            await db.flush()
            frame = {"type": "CALLBACK", "headers": {"messageId": "delivery", "topic": group_stream.TOPIC},
                     "data": json.dumps(message)}
            ack = json.loads(await group_stream.acknowledge(frame))
            assert ack["code"] == 200 and ack["headers"]["messageId"] == "delivery"
            assert not await bot.receive(db, message, NOW)
            command = await db.scalar(select(bot.Command))
            if mode == "unbound":
                assert not command
                return
            assert command.actor_id == user.id
            if mode == "disabled":
                user.status = 1
            if mode == "stopped":
                config.business_group = "cidOther"
            if mode == "expired":
                command.received_at -= timedelta(minutes=6)
            if mode == "retired_fill":
                command.action, command.buyer_no = "fill", "990099"
            await db.flush()
            sender = AsyncMock(side_effect=[TimeoutError(), None])
            monkeypatch.setattr(bot, "send_group", sender)
            await bot.drain(None)
            await bot.drain(None)
            await bot.drain(None)
            assert command.processed_at and command.replied_at
            assert sender.await_count == (0 if mode in {"disabled", "stopped"} else 2)
            actions = list(await db.scalars(select(OrderActionModel)))
            if mode == "retry":
                assert len(actions) == 1 and actions[0].actor_id == user.id
                assert row.state == "pending"
            else:
                assert not actions and row.state == "paused"
            if mode == "switched":
                assert "管理员" in command.result
            if mode == "retired_fill":
                assert "指令已停用" in command.result
            await db.rollback()

    asyncio.run(run())


def test_system_alerts_and_recovery(test_client, message, monkeypatch):
    async def run():
        async with async_db_session() as db:
            substitute_db(db, monkeypatch)
            await seed(db)
            config = await db.get(OrderConfigModel, 1)
            sender = AsyncMock(side_effect=[TimeoutError(), None, None])
            monkeypatch.setattr(monitor, "send_ai_group_notice", sender)
            for _ in range(2):
                monitor.update(config, "销售同步", True)
            assert not config.sync_health["pending"]
            for _ in range(3):
                monitor.update(config, "销售同步", True)
            assert len(config.sync_health["pending"]) == 1
            monkeypatch.setenv("DINGTALK_AI_NOTIFICATION_CONVERSATION_ID", "")
            await monitor.flush_alerts(None)
            sender.assert_not_awaited()
            assert len(config.sync_health["pending"]) == 1
            monkeypatch.setenv("DINGTALK_AI_NOTIFICATION_CONVERSATION_ID", "cidSystem")
            await monitor.flush_alerts(None)
            assert len(config.sync_health["pending"]) == 1
            await monitor.flush_alerts(None)
            monitor.update(config, "销售同步", False)
            monitor.update(config, "销售同步", False)
            monitor.update(config, "采购同步", True, immediate=True)
            assert len(config.sync_health["pending"]) == 2
            config.cli_expires_at = NOW + timedelta(days=30)
            for n in (30, 7, 1, 0):
                for _ in range(2):
                    monitor.expiration(config, config.cli_expires_at - timedelta(days=n))
            assert len(config.sync_health["pending"]) == 6
            await monitor.flush_alerts(None)
            assert not config.sync_health["pending"]
            assert sender.await_count == 3
            assert all(c.args[1].conversation_id == "cidSystem" for c in sender.await_args_list)
            await db.rollback()

    asyncio.run(run())


def test_audit_command_only_in_bound_group(message):
    request = {**message, "text": {"content": "审核 123"}}
    _, command = bot.parse(request, "cidTest", NOW)
    assert (command.action, command.sid) == ("audit", "123")
    assert not bot.parse(request, "other", NOW)
    assert not bot.parse({**request, "text": {"content": "审核 123 456"}}, "cidTest", NOW)
