"""商品中心 · 平台采集会话对接配置（读后端 env，不改框架 setting.py）。

会话协调服务由 codex 部署在 collector 服务器，本仓只做同源代理（ADR-0046 决策 14a）。
配置写在 backend/env/.env.{ENVIRONMENT}，只有两项是必须的：

    CAPTURE_SESSION_API_BASE=https://<collector 域名>/api/v1/selection/platform-session
    CAPTURE_SESSION_TOKEN=<collector 后台签发的调用令牌>

执行端标识、平台与账号别名走 capabilities 接口，不写死在页面或配置里。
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
    CAPTURE_SESSION_TOKEN: str = ""


@lru_cache(maxsize=1)
def capture_settings() -> _CaptureSettings:
    return _CaptureSettings()
