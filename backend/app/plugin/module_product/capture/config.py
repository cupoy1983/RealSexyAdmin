"""商品中心 · 平台采集会话对接配置（读后端 env，不改框架 setting.py）。

传输层是 `infra` 的 `CollectorClient`，各中心 service 直接导入（ADR-0046 决策 14a）。
配置写在 backend/env/.env.{ENVIRONMENT}，只有一项是必须的：

    CAPTURE_SESSION_CREDENTIALS_FILE=D:/path/to/product-service-credentials.json

凭据文件格式 `{"api_url": "...", "api_key": "..."}`，由部署方私有保存，
不进 Git、不进前端、不进日志；`CollectorClient.from_file()` 读取时会拒绝符号链接。
可选：`CAPTURE_SESSION_NAME` 是 1688 账号别名（会话名），默认 `default-1688`。

env 在进程启动时读一次，改配置需重启后端；进程环境变量优先于 env 文件。
"""

import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.path_conf import ENV_DIR


class _CaptureSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_DIR / f".env.{os.getenv('ENVIRONMENT', 'dev')}",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    CAPTURE_SESSION_CREDENTIALS_FILE: str = ""
    DIANXIAOMI_COLLECTOR_CREDENTIALS_FILE: str = ""
    CAPTURE_SESSION_NAME: str = "default-1688"
    CAPTURE_SELECTION_SCHEMA: str = ""
    RSADMIN_AI_BASE_URL: str = ""
    RSADMIN_AI_API_KEY: str = ""
    RSADMIN_AI_MODEL: str = ""
    RSADMIN_AI_FALLBACK_BASE_URL: str = ""
    RSADMIN_AI_FALLBACK_API_KEY: str = ""
    RSADMIN_AI_FALLBACK_MODEL: str = ""


@lru_cache(maxsize=1)
def capture_settings() -> _CaptureSettings:
    return _CaptureSettings()
