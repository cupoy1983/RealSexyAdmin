"""钉钉 Stream 入口仅登记指令。执行、审计和回复分别提交。"""

import asyncio
import hashlib
import re
from datetime import UTC, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config.setting import settings
from app.core.database import async_db_session
from app.core.exceptions import CustomException
from app.core.logger import logger
from app.modules.system.user.model import UserModel
from app.plugin.module_internal.account.model import ExternalAccountBindingModel as Binding

from .model import GroupCommandModel as Command
from .model import OrderConfigModel
from .notification import notice_settings, routing, send_group
from .recovery import OrderRecovery
from .service import utcnow


def digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def parse(message, group, now):
    config = notice_settings()
    corp = config.ORDER_DINGTALK_CORP_ID.get_secret_value()
    if (not config.ORDER_DINGTALK_STREAM_ENABLED or not config.ORDER_DINGTALK_NOTIFY_ENABLED
            or not group or not corp or not settings.DINGTALK_APP_KEY or not isinstance(message, dict)
            or message.get("conversationId") != group or message.get("conversationType") != "2"
            or message.get("senderCorpId") != corp or message.get("robotCode") != settings.DINGTALK_APP_KEY
            or message.get("msgtype") != "text" or message.get("isInAtList") is not True):
        return
    staff, mid, created = message.get("senderStaffId"), message.get("msgId"), message.get("createAt")
    if (not all(isinstance(s, str) and s.strip() and len(s) <= 256 for s in (staff, mid))
            or type(created) is not int or not -30 <= now.replace(tzinfo=UTC).timestamp() - created / 1000 <= 300):
        return
    text = message.get("text")
    content = text.get("content") if isinstance(text, dict) else None
    if not isinstance(content, str) or len(content) > 160:
        return
    match = re.fullmatch(r"(重新处理|审核)[ \t]+([0-9]{1,64})", content.strip())
    if not match:
        return
    return staff, Command(digest=digest(corp, mid), channel=digest(corp, group, staff), sid=match[2],
                          action="audit" if match[1] == "审核" else "retry", received_at=now)


async def identity(db, *criteria):
    return (await db.execute(select(UserModel.id, Binding.external_user_id).join(
        Binding, Binding.oa_user_id == UserModel.id).where(
        Binding.system_type == "dingtalk", Binding.status == 0, Binding.is_deleted.is_(False),
        UserModel.status == 0, UserModel.is_deleted.is_(False), *criteria))).one_or_none()


async def receive(db, message, now):
    route = routing(await db.get(OrderConfigModel, 1))
    if route.business == route.system:
        return
    parsed = parse(message, route.business, now)
    if not parsed:
        return
    staff, command = parsed
    actor = await identity(db, Binding.external_user_id == staff)
    if not actor or actor[1] != staff or await db.get(Command, command.digest):
        return
    command.actor_id = actor[0]
    try:
        async with db.begin_nested():
            db.add(command)
            await db.flush()
    except IntegrityError:
        if not await db.get(Command, command.digest, with_for_update=True):
            raise
        return
    return command.digest


async def authorized_group(db, command):
    route = routing(await db.get(OrderConfigModel, 1))
    actor = await identity(db, UserModel.id == command.actor_id)
    config = notice_settings()
    corp = config.ORDER_DINGTALK_CORP_ID.get_secret_value()
    if (actor and corp and config.ORDER_DINGTALK_STREAM_ENABLED and config.ORDER_DINGTALK_NOTIFY_ENABLED
            and route.business and route.business != route.system
            and digest(corp, route.business, actor[1]) == command.channel):
        return route.business


async def execute(db, command, now):
    if command.processed_at:
        return
    command.processed_at = now
    if not await authorized_group(db, command):
        command.result, command.replied_at = "群或账号绑定已变化，已拒绝", now
        return
    if now - command.received_at > timedelta(minutes=5):
        command.result = "指令已过期，请核实订单后重新发送"
        return
    try:
        async with db.begin_nested(), asyncio.timeout(90):
            if command.action == "retry":
                result = await OrderRecovery(db).retry(command.sid, command.actor_id)
                command.result = "已排队，下一轮重新校验，尚未下单" if result["changed"] else "已在待处理队列"
            elif command.action == "audit":
                from .self_audit import confirm_message

                command.result = await confirm_message(db, command.sid, command.actor_id, command.received_at)
            elif command.action == "fill":
                command.result = "回填采购单号指令已停用，请人工核对快麦和 1688"
            else:
                raise CustomException(msg="不支持的指令")
    except CustomException as exc:
        command.result = ("请联系管理员开启总开关及单店开关" if "开关关闭" in exc.msg
                          else "未通过订单核对，请在订单中心检查状态与采购记录")
    except Exception as exc:
        logger.warning("群指令执行异常，类型 {}", type(exc).__name__)
        command.result = "核对未完成，请在订单中心检查处理记录"


async def drain(redis):
    async with async_db_session() as db:
        keys = list(await db.scalars(select(Command.digest).where(Command.replied_at.is_(None))
                                     .order_by(Command.attempts, Command.received_at).limit(20)))
    for key in keys:
        async with async_db_session() as db, db.begin():
            command = await db.get(Command, key, with_for_update=True)
            await execute(db, command, utcnow())
        async with async_db_session() as db, db.begin():
            command = await db.get(Command, key, with_for_update=True)
            if command.replied_at:
                continue
            group = await authorized_group(db, command)
            if group:
                command.attempts += 1
                try:
                    await send_group(redis, f"快麦系统订单号 {command.sid}，{command.result}", target=group)
                except Exception as exc:
                    logger.warning("群指令回复失败，类型 {}", type(exc).__name__)
                    continue
            command.replied_at = utcnow()
