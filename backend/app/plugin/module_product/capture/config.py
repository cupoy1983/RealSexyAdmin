"""商品中心 · 平台采集会话对接配置（读后端 env，不改框架 setting.py）。

`CollectorClient` 在 `app/plugin/infra/`，各中心 service 直接导入（ADR-0046 决策 14a）。
配置写在 backend/env/.env.{ENVIRONMENT}：

    CAPTURE_SESSION_API_BASE=https://<collector 域名>/collector/v1
    CAPTURE_SESSION_SERVICE_KEY=<collector 签发的服务密钥>
    CAPTURE_SESSION_NAME=default          # 可选，1688 账号别名，全公司一个

前两项是必须的；服务密钥只进后台配置，绝不进前端或日志。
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

    CAPTURE_SESSION_API_BASE: str = ""
    CAPTURE_SESSION_SERVICE_KEY: str = ""
    CAPTURE_SESSION_NAME: str = "default"


@lru_cache(maxsize=1)
def capture_settings() -> _CaptureSettings:
    return _CaptureSettings()
