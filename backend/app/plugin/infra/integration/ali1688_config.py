"""Configuration for the 1688 buyer API."""

import os
from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.path_conf import ENV_DIR


class Ali1688Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_DIR / f".env.{os.getenv('ENVIRONMENT', 'dev')}", extra="ignore", case_sensitive=True)
    ALI1688_APP_KEY: SecretStr = SecretStr("")
    ALI1688_APP_SECRET: SecretStr = SecretStr("")
    ALI1688_ACCESS_TOKEN: SecretStr = SecretStr("")


@lru_cache
def ali1688_settings():
    return Ali1688Settings()
