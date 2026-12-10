"""Send AI group notices using the existing OA DingTalk environment."""

import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import dotenv_values

from app.config.path_conf import ENV_DIR
from app.config.setting import settings

from .dingtalk_client import DingtalkClient

GROUP_ENV = "DINGTALK_AI_NOTIFICATION_CONVERSATION_ID"


@dataclass(frozen=True, repr=False)
class AIGroupNotification:
    conversation_id: str
    credentials: tuple[str, str]


@lru_cache(maxsize=4)
def _group_from_env_file(environment: str) -> str:
    return dotenv_values(ENV_DIR / f".env.{environment}", encoding="utf-8-sig", interpolate=False).get(GROUP_ENV) or ""


def notification_group_id() -> str:
    group = os.getenv(GROUP_ENV)
    if group is None:
        group = _group_from_env_file(os.getenv("ENVIRONMENT", "dev"))
    return group.strip()


def load_ai_notification_config(*, required: bool = False) -> AIGroupNotification | None:
    conversation_id = notification_group_id()
    if not conversation_id:
        if required:
            raise ValueError("AI 通知群会话 ID 未设置")
        return None
    app_key, app_secret = settings.DINGTALK_APP_KEY.strip(), settings.DINGTALK_APP_SECRET.strip()
    if not app_key or not app_secret:
        raise ValueError("AI 通知群缺少现有钉钉应用凭据")
    return AIGroupNotification(conversation_id, (app_key, app_secret))


async def send_ai_group_notice(redis, config: AIGroupNotification, content: str) -> str:
    return await DingtalkClient(redis).send_ro_text_to_group(
        conversation_id=config.conversation_id, content=content, credentials=config.credentials,
    )
