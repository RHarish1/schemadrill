"""Request limits, counted in Redis or in memory."""

import logging

from starlette.datastructures import State

from app.api.errors import ApiError
from app.config import Settings, get_request_id
from app.reliability import RateLimitResult

logger = logging.getLogger(__name__)


async def check_per_minute(
    state: State, settings: Settings, key: str, limit: int
) -> RateLimitResult | None:
    """Count one request. Returns None if the limiter is down and REDIS_FAIL_OPEN allows that."""
    try:
        return await state.rate_limiter.check(key, limit, 60)
    except Exception as error:
        logger.warning(
            "rate_limiter_unavailable request_id=%s error_type=%s",
            get_request_id(),
            type(error).__name__,
        )
        if not settings.redis_fail_open:
            raise ApiError(503, "Rate limiter unavailable") from error
        return None
