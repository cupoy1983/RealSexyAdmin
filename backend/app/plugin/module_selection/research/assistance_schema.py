import base64

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AssistanceFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str = Field(pattern=r"^(waiting|closed)$")
    code: str = Field(pattern=r"^(captcha|human_verification|delivery_unverified)$")
    frame_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    image: str | None = Field(default=None, max_length=700000)
    width: int = Field(default=1280, ge=1, le=4096)
    height: int = Field(default=720, ge=1, le=2160)
    message: str = Field(default="等待人工处理", max_length=160)

    @model_validator(mode="after")
    def image_format(self):
        if self.state == "waiting":
            if not self.frame_id or not self.image:
                raise ValueError("接管页面需要完整截图")
            try:
                raw = base64.b64decode(self.image, validate=True)
            except ValueError:
                raise ValueError("接管截图编码无效") from None
            if len(raw) > 512000 or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
                raise ValueError("接管截图格式或大小无效")
        return self


class AssistanceCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern=r"^(click|text|enter|backspace|tab|resume|stop)$")
    frame_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    x: int | None = Field(default=None, ge=0, le=4095)
    y: int | None = Field(default=None, ge=0, le=2159)
    secret: str | None = Field(default=None, max_length=256)
