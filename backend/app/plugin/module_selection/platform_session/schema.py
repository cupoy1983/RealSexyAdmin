from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .model import SessionReason, SessionState

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,48}$")]
SessionName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}$")]
OperationID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class SessionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collector_id: Identifier
    platform: Identifier
    account: SessionName = "default"


class CheckRequest(SessionScope):
    force: bool = False


class PollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platforms: list[Identifier] = Field(min_length=1, max_length=20)


class SessionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: OperationID
    secret: str = Field(min_length=20, max_length=256, repr=False)
    state: SessionState
    reason: SessionReason
    token: str | None = Field(default=None, pattern=r"^[0-9]{10,12}\.[a-f0-9]{32}\.[a-f0-9]{64}$", repr=False)


class SessionObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Identifier
    account: SessionName = "default"
    generation: int = Field(ge=0)
    observed_at: float = Field(ge=0, allow_inf_nan=False)
    state: SessionState
    reason: SessionReason
