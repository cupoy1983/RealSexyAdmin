import base64
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AssistanceFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str = Field(pattern=r"^(preparing|waiting|frame_unavailable|desktop|cooldown|closed)$")
    code: str = Field(pattern=r"^(captcha|human_verification|delivery_unverified)$")
    frame_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    image: str | None = Field(default=None, max_length=700000)
    width: int = Field(default=1280, ge=1, le=4096)
    height: int = Field(default=720, ge=1, le=2160)
    message: str = Field(default="等待人工处理", max_length=160)
    resume_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    reload_supported: bool = False
    episode: int | None = Field(default=None, ge=1)
    http_transport: bool = False
    desktop_failed: bool = False

    @model_validator(mode="after")
    def image_format(self):
        if (self.state == "cooldown") != (self.resume_at is not None):
            raise ValueError("冷却状态必须提供继续时间")
        if self.state == "waiting":
            if not self.frame_id or not self.image:
                raise ValueError("接管页面需要完整截图")
            try:
                raw = base64.b64decode(self.image, validate=True)
            except ValueError:
                raise ValueError("接管截图编码无效") from None
            if len(raw) > 512000 or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
                raise ValueError("接管截图格式或大小无效")
        elif self.image is not None or self.frame_id is not None:
            raise ValueError("只有操作画面可以携带截图")
        return self


class AssistanceCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern=r"^(click|text|enter|backspace|tab|resume|stop|reload)$")
    frame_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    x: int | None = Field(default=None, ge=0, le=4095)
    y: int | None = Field(default=None, ge=0, le=2159)
    secret: str | None = Field(default=None, max_length=256)


class DesktopPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["open", "send", "receive", "close"]
    ticket: str = Field(pattern=r"^selection\.[a-f0-9]{64}$")
    data: str | None = Field(default=None, max_length=87500)


class DesktopExchange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret: DesktopPacket
