"""Request limits, counted in Redis or in memory."""

import asyncio
import logging
from datetime import UTC, datetime

from starlette.datastructures import State

from app.api.errors import ApiError
from app.config import Settings, get_request_id
from app.reliability import RateLimitResult

logger = logging.getLogger(__name__)

_REQUEST_LIMIT_TIMEOUT_SECONDS = 1.0


async def enforce_request_limit(state: State, settings: Settings, user_id: str) -> None:
    """Limit all of one user's requests, before any of them reaches our database.

    This only guards against overload, so requests pass if the limiter is down or slow, whatever
    REDIS_FAIL_OPEN says. Otherwise a Redis outage would take down every page.
    """
    try:
        async with asyncio.timeout(_REQUEST_LIMIT_TIMEOUT_SECONDS):
            result = await state.rate_limiter.check(
                f"user:{user_id}", settings.rate_limit_requests, settings.rate_limit_window_seconds
            )
    except Exception as error:
        logger.warning(
            "request_limit_skipped request_id=%s error_type=%s",
            get_request_id(),
            type(error).__name__,
        )
        return
    if not result.allowed:
        state.metrics.increment("rate_limit_rejections")
        logger.info("request_limit_rejected request_id=%s", get_request_id())
        raise ApiError(
            429,
            "Too many requests. Please wait a moment and try again.",
            code="rate_limited",
            headers={"Retry-After": str(result.retry_after)},
        )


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
            raise ApiError(
                503, "Rate limiter unavailable", code="rate_limiter_unavailable"
            ) from error
        return None


async def enforce_query_quota(state: State, settings: Settings, user_id: str, tier: str) -> int:
    """Count one query and return how many the user has left."""
    if tier == "free":
        return await _enforce_free_quota(state, settings, user_id)
    return await _enforce_byok_quota(state, settings, user_id)


async def _enforce_free_quota(state: State, settings: Settings, user_id: str) -> int:
    today = datetime.now(UTC).strftime("%Y%m%d")
    buckets = (
        (f"free:hour:{user_id}", settings.free_tier_hourly_limit, 3600),
        (f"free:day:{user_id}", settings.free_tier_daily_limit, 86400),
        (f"free:global:{today}", settings.free_tier_global_daily_limit, 86400),
    )
    remaining = []
    for key, limit, window in buckets:
        try:
            result = await state.rate_limiter.check(key, limit, window)
        except Exception as error:
            # REDIS_FAIL_OPEN is ignored here: free queries spend our own Gemini key.
            _log_limiter_down("free", error)
            raise ApiError(
                503, "Rate limiter unavailable", code="rate_limiter_unavailable"
            ) from error
        if not result.allowed:
            state.metrics.increment("free_tier_rejections")
            state.metrics.increment("rate_limit_rejections")
            logger.info("free_tier_rate_limit_rejected request_id=%s", get_request_id())
            raise ApiError(
                429,
                "Free tier limit reached. Add your own Gemini API key in Settings to continue "
                "with your own quota.",
                code="free_tier_exhausted",
                headers=_blocked_headers(result),
            )
        remaining.append(result.remaining)
    return min(remaining)


async def _enforce_byok_quota(state: State, settings: Settings, user_id: str) -> int:
    limit = settings.byok_rate_limit_per_minute
    try:
        result = await state.rate_limiter.check(f"byok:{user_id}", limit, 60)
    except Exception as error:
        _log_limiter_down("byok", error)
        if not settings.redis_fail_open:
            raise ApiError(
                503, "Rate limiter unavailable", code="rate_limiter_unavailable"
            ) from error
        return limit
    if not result.allowed:
        state.metrics.increment("rate_limit_rejections")
        logger.info("byok_rate_limit_rejected request_id=%s", get_request_id())
        raise ApiError(
            429, "Rate limit exceeded", code="rate_limited", headers=_blocked_headers(result)
        )
    return result.remaining


def _log_limiter_down(tier: str, error: Exception) -> None:
    logger.warning(
        "rate_limiter_unavailable request_id=%s tier=%s error_type=%s",
        get_request_id(),
        tier,
        type(error).__name__,
    )


def _blocked_headers(result: RateLimitResult) -> dict[str, str]:
    return {"Retry-After": str(result.retry_after), "X-RateLimit-Remaining": "0"}
