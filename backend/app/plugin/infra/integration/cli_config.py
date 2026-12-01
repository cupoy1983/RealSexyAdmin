"""后端 CLI 维护开关；从当前环境的 env 文件读取，进程环境变量优先。"""

import os
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.path_conf import ENV_DIR


class CliSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_DIR / f".env.{os.getenv('ENVIRONMENT', 'dev')}",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # 显式开启才执行维护；生产环境不配置或留空时均关闭。
    CLI_SKILL_SYNC_ENABLED: bool = False
    CLI_UPDATE_CHECK_ENABLED: bool = False

    @field_validator("CLI_SKILL_SYNC_ENABLED", "CLI_UPDATE_CHECK_ENABLED", mode="before")
    @classmethod
    def blank_disables_maintenance(cls, value):
        return False if isinstance(value, str) and not value.strip() else value


@lru_cache(maxsize=1)
def cli_settings() -> CliSettings:
    return CliSettings()
