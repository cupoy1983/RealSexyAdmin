"""仅经钉钉官方网关建立出站连接，不接收入站 HTTP 指令。"""

import asyncio
import json
from contextlib import asynccontextmanager
from urllib.parse import quote_plus, urlsplit

import httpx
from redis.asyncio import Redis
from websockets.asyncio.client import connect

from app.config.setting import settings
from app.core.database import async_db_session
from app.core.logger import logger

from .group_commands import drain, receive
from .notification import notice_settings
from .service import utcnow

TOPIC = "/v1.0/im/bot/messages/get"
GATEWAY = "https://api.dingtalk.com/v1.0/gateway/connections/open"


async def acknowledge(frame):
    headers = frame["headers"]
    topic = headers["topic"]
    message_id = headers["messageId"]
    data = frame.get("data", "{}")
    if isinstance(data, str):
        data = json.loads(data)
    if frame["type"] == "SYSTEM":
        if topic == "disconnect":
            return None
        payload = data
    elif frame["type"] == "CALLBACK" and topic == TOPIC:
        async with async_db_session() as db, db.begin():
            await receive(db, data, utcnow())
        payload = {"response": "OK"}
    else:
        return None
    return json.dumps({"code": 200, "headers": {"messageId": message_id, "contentType": "application/json"},
                       "message": "OK", "data": json.dumps(payload)})


async def listen():
    async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
        response = await client.post(GATEWAY, json={
            "clientId": settings.DINGTALK_APP_KEY, "clientSecret": settings.DINGTALK_APP_SECRET,
            "subscriptions": [{"type": "CALLBACK", "topic": TOPIC}], "ua": "order-center/1.0",
            "localIp": "127.0.0.1",
        })
        response.raise_for_status()
        data = response.json()
    endpoint = urlsplit(data["endpoint"])
    if (endpoint.scheme != "wss" or not (endpoint.hostname or "").endswith(".dingtalk.com")
            or endpoint.username or endpoint.query or endpoint.fragment or not data.get("ticket")):
        raise ValueError("钉钉连接响应异常")
    uri = data["endpoint"] + "?ticket=" + quote_plus(data["ticket"])
    async with connect(uri, proxy=None, open_timeout=15, max_size=262144) as socket:
        async for raw in socket:
            ack = await acknowledge(json.loads(raw))
            if ack is None:
                break
            await socket.send(ack)


async def repeat(fn, delay):
    while True:
        try:
            await fn()
        except Exception as exc:
            logger.warning("订单群任务 {} 暂不可用，类型 {}", fn.__name__, type(exc).__name__)
        await asyncio.sleep(delay)


@asynccontextmanager
async def stream_lifespan():
    config = notice_settings()
    if not config.ORDER_DINGTALK_STREAM_ENABLED or not config.ORDER_DINGTALK_NOTIFY_ENABLED:
        yield
        return
    if not (settings.DINGTALK_APP_KEY and settings.DINGTALK_APP_SECRET and config.ORDER_DINGTALK_CORP_ID.get_secret_value()):
        logger.warning("群指令未启动，请检查企业标识和应用配置")
        yield
        return
    redis = Redis.from_url(settings.REDIS_URI)

    async def consume():
        await drain(redis)

    tasks = [asyncio.create_task(repeat(listen, 10)), asyncio.create_task(repeat(consume, 5))]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await redis.aclose()
