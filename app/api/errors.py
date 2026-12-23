"""The error type every endpoint raises, and the mapping from lower-level failures to it."""

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_request_id
from app.connections import (
    ConnectionLimitError,
    ConnectionMismatchError,
    ConnectionNotFoundError,
    CredentialsError,
    DatabaseTimeoutError,
    DatabaseUnreachableError,
    IdempotencyKeyReusedError,
    IngestInProgressError,
    TooManyTablesError,
)
from app.models import ExecutionTraceResponse
from app.reliability import ReliabilityMetrics, classify_provider_error

logger = logging.getLogger(__name__)

INVALID_KEY_DETAIL = "Your Gemini key was rejected. Update it in Settings."


class ApiError(HTTPException):
    """An error response: `detail` for people, `code` for programs, and sometimes a trace."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str,
        headers: dict[str, str] | None = None,
        execution_trace: ExecutionTraceResponse | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code
        self.execution_trace = execution_trace


async def api_error_handler(_request: Request, error: ApiError) -> JSONResponse:
    content: dict[str, object] = {"detail": error.detail, "code": error.code}
    if error.execution_trace is not None:
        content["execution_trace"] = error.execution_trace.model_dump()
    return JSONResponse(status_code=error.status_code, content=content, headers=error.headers)


async def validation_error_handler(
    _request: Request, error: RequestValidationError
) -> JSONResponse:
    """FastAPI's usual 422 body, a list under `detail`, plus a code."""
    content = {"detail": jsonable_encoder(error.errors()), "code": "validation_error"}
    return JSONResponse(status_code=422, content=content)


async def framework_error_handler(_request: Request, error: StarletteHTTPException) -> JSONResponse:
    """Errors raised by the framework itself, such as an unknown URL or a wrong method."""
    codes = {400: "bad_request", 404: "not_found", 405: "method_not_allowed"}
    content = {"detail": error.detail, "code": codes.get(error.status_code, "http_error")}
    return JSONResponse(status_code=error.status_code, content=content, headers=error.headers)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, framework_error_handler)


def connection_error(error: Exception, *, user_id: str, metrics: ReliabilityMetrics) -> ApiError:
    """Log a failure involving a user's database and return the error to raise.

    Call it from an `except` block: the unexpected case logs the active traceback.
    """
    request_id = get_request_id()
    if isinstance(error, CredentialsError):
        metrics.increment("db_credentials_rejected")
        # Not the message: it can quote a malformed URL, and with it a piece of the password.
        logger.warning(
            "connection_credentials_rejected request_id=%s user_id=%s code=%s",
            request_id,
            user_id,
            error.code,
        )
        return ApiError(403, error.message, code=error.code)
    if isinstance(error, ConnectionMismatchError):
        metrics.increment("db_credentials_rejected")
        logger.warning(
            "connection_mismatch request_id=%s user_id=%s detail=%s",
            request_id,
            user_id,
            error.message,
        )
        return ApiError(403, error.message, code=error.code)
    if isinstance(error, DatabaseUnreachableError):
        metrics.increment("user_db_unreachable")
        logger.warning(
            "connection_db_unreachable request_id=%s user_id=%s detail=%s",
            request_id,
            user_id,
            error.message[:120],
        )
        return ApiError(503, error.message, code=error.code)
    if isinstance(error, DatabaseTimeoutError):
        metrics.increment("ingest_failures")
        logger.warning(
            "connection_db_timeout request_id=%s user_id=%s detail=%s",
            request_id,
            user_id,
            error.message,
        )
        return ApiError(504, error.message, code=error.code)
    if isinstance(error, ConnectionLimitError):
        logger.warning(
            "connection_limit_reached request_id=%s user_id=%s detail=%s",
            request_id,
            user_id,
            error.message,
        )
        return ApiError(409, error.message, code=error.code)
    if isinstance(error, IngestInProgressError):
        return ApiError(409, error.message, code=error.code)
    if isinstance(error, (TooManyTablesError, IdempotencyKeyReusedError)):
        return ApiError(422, error.message, code=error.code)
    if isinstance(error, ConnectionNotFoundError):
        return ApiError(404, error.message, code=error.code)
    metrics.increment("ingest_failures")
    logger.exception(
        "connection_operation_failed request_id=%s user_id=%s error_type=%s",
        request_id,
        user_id,
        type(error).__name__,
    )
    return ApiError(500, "Connection operation failed", code="internal_error")


def provider_error(
    error: Exception,
    *,
    db: str,
    tier: str,
    elapsed_ms: float,
    metrics: ReliabilityMetrics,
    execution_trace: ExecutionTraceResponse | None,
    rate_limit_remaining: int,
) -> ApiError:
    """Log a failed query and return the error to raise.

    Call it from an `except` block: the unexpected case logs the active traceback.
    """
    request_id = get_request_id()
    info = classify_provider_error(error)
    headers = {"X-RateLimit-Remaining": str(rate_limit_remaining)}

    if info.category == "invalid_key":
        metrics.increment("invalid_key_errors")
        logger.warning(
            "query_invalid_llm_key request_id=%s db=%s duration_ms=%.0f error_type=%s "
            "root_error_type=%s status_code=%s detail=%r",
            request_id,
            db,
            elapsed_ms,
            type(error).__name__,
            info.root_error_type,
            info.status_code,
            info.detail,
        )
        return ApiError(
            403,
            INVALID_KEY_DETAIL,
            code="invalid_llm_key",
            headers=headers,
            execution_trace=execution_trace,
        )

    if info.category in ("rate_limit", "unavailable") and info.retry_after_seconds is not None:
        headers["Retry-After"] = str(info.retry_after_seconds)

    if info.category == "rate_limit":
        metrics.increment("provider_rate_limits")
        logger.warning(
            "query_provider_rate_limited request_id=%s db=%s tier=%s duration_ms=%.0f "
            "error_type=%s root_error_type=%s status_code=%s retry_after=%s detail=%r",
            request_id,
            db,
            tier,
            elapsed_ms,
            type(error).__name__,
            info.root_error_type,
            info.status_code,
            info.retry_after_seconds,
            info.detail,
        )
        if tier == "byok":
            return ApiError(
                429,
                "Your Gemini API key quota was exceeded. Wait a moment, switch models, "
                "or check your Google AI quota.",
                code="llm_quota_exceeded",
                headers=headers,
                execution_trace=execution_trace,
            )
        return ApiError(
            429,
            "The free tier AI model is temporarily busy. Please try again in a moment "
            "or add your own Gemini API key in Settings.",
            code="llm_rate_limited",
            headers=headers,
            execution_trace=execution_trace,
        )

    if info.category == "unavailable":
        metrics.increment("provider_unavailable")
        logger.warning(
            "query_provider_unavailable request_id=%s db=%s duration_ms=%.0f error_type=%s "
            "root_error_type=%s status_code=%s retry_after=%s detail=%r",
            request_id,
            db,
            elapsed_ms,
            type(error).__name__,
            info.root_error_type,
            info.status_code,
            info.retry_after_seconds,
            info.detail,
        )
        return ApiError(
            503,
            "The AI model is temporarily busy or unavailable. Please try again in a moment.",
            code="llm_unavailable",
            headers=headers,
            execution_trace=execution_trace,
        )

    metrics.increment("query_failures")
    logger.exception(
        "query_failed request_id=%s db=%s duration_ms=%.0f error_type=%s "
        "root_error_type=%s status_code=%s",
        request_id,
        db,
        elapsed_ms,
        type(error).__name__,
        info.root_error_type,
        info.status_code,
    )
    # Without a trace this response has never carried the quota header.
    return ApiError(
        500,
        "Query failed",
        code="internal_error",
        headers=headers if execution_trace is not None else None,
        execution_trace=execution_trace,
    )
