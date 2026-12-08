"""Observe which candidate credential actually claimed and returned a batch."""

from redis.exceptions import RedisError

from app.core.logger import logger

PROOF_TTL_SECONDS = 3600


def evidence_key(rotation_id: str, run_id: int, operation: str) -> str:
    return f"selection:credential-rotation:{rotation_id}:{run_id}:{operation}"


def result_key(rotation_id: str) -> str:
    return f"selection:credential-rotation:{rotation_id}:completed"


async def record_claim(request, run_id: int) -> None:
    rotation_id = getattr(request.state, "collector_rotation_id", None)
    if rotation_id is not None:
        try:
            await request.app.state.redis.set(evidence_key(rotation_id, run_id, "claim"), "1", ex=PROOF_TTL_SECONDS)
        except RedisError:
            logger.warning("无法记录采集端凭据轮换领取证据")


async def record_result(request, run_id: int) -> None:
    rotation_id = getattr(request.state, "collector_rotation_id", None)
    if rotation_id is not None:
        try:
            redis = request.app.state.redis
            if await redis.get(evidence_key(rotation_id, run_id, "claim")):
                await redis.set(result_key(rotation_id), str(run_id), ex=PROOF_TTL_SECONDS)
        except RedisError:
            logger.warning("无法记录采集端凭据轮换回传证据")
