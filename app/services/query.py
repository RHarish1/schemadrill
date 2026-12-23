"""Run one question: check what it targets, run the pipeline within a deadline, log the result."""

import asyncio
import logging
import time
from dataclasses import dataclass

from pydantic import SecretStr
from starlette.datastructures import State

from app.api.errors import ApiError, connection_error, provider_error
from app.config import Settings, get_request_id
from app.connections import (
    ConnectionMismatchError,
    ConnectionNotFoundError,
    CredentialsError,
    DatabaseTimeoutError,
    DatabaseUnreachableError,
    TenantConnectionSummary,
    get_connection,
)
from app.llm_client import ModelRoutingState
from app.models import QueryRequest, QueryResult
from app.pipeline import run_pipeline
from app.services.models import LlmCredentials, ModelPlan
from app.services.slots import HeldSlots
from app.tenant import user_has_dataset
from app.trace import InternalTrace, build_public_execution_trace

logger = logging.getLogger(__name__)

_USER_DATABASE_ERRORS = (
    CredentialsError,
    ConnectionMismatchError,
    DatabaseUnreachableError,
    DatabaseTimeoutError,
)


@dataclass(frozen=True)
class QueryTarget:
    """The user's own database, or a demo dataset when `connection` is None."""

    connection: TenantConnectionSummary | None = None
    db_url: SecretStr | None = None


async def resolve_target(
    settings: Settings,
    payload: QueryRequest,
    user_id: str,
    tier: str,
    db_url: SecretStr | None,
) -> QueryTarget:
    if payload.connection_id is None:
        if not await asyncio.to_thread(user_has_dataset, user_id, payload.db, settings):
            raise ApiError(404, "Dataset not found", code="dataset_not_found")
        return QueryTarget()

    if tier == "free" and not settings.allow_free_tier_on_user_db:
        raise ApiError(
            403,
            "Bring your own API key (BYOK) in Settings to query your own Neon database.",
            code="byok_required",
        )
    if db_url is None:
        raise ApiError(403, "Missing X-DB-Url header", code="db_credentials_required")
    try:
        connection = await asyncio.to_thread(
            get_connection, payload.connection_id, user_id, settings
        )
    except ConnectionNotFoundError as error:
        raise ApiError(404, "Connection not found", code="not_found") from error
    if connection.ingest_status != "ready":
        raise ApiError(
            409,
            f"Connection status is '{connection.ingest_status}', expected 'ready'.",
            code="connection_not_ready",
        )
    if connection.is_expired:
        raise ApiError(
            409,
            "Connection schema has expired. Please re-ingest this connection.",
            code="schema_stale",
        )
    if payload.db not in connection.schemas:
        raise ApiError(404, "Schema not found in this connection", code="not_found")
    return QueryTarget(connection=connection, db_url=db_url)


async def run_query(
    state: State,
    settings: Settings,
    payload: QueryRequest,
    *,
    user_id: str,
    llm: LlmCredentials,
    target: QueryTarget,
    plan: ModelPlan,
    slots: HeldSlots,
    quota_left: int,
) -> QueryResult:
    request_id = get_request_id()
    started = time.perf_counter()
    routing = ModelRoutingState(
        provider_name=llm.provider_name,
        model_name=plan.model,
        fallback_model=plan.fallback,
        max_total_provider_calls=settings.max_total_provider_calls,
        provider_max_attempts=plan.provider_max_attempts,
        deadline=time.monotonic() + settings.query_deadline_seconds,
    )
    logger.info(
        "query_started request_id=%s db=%s tier=%s model=%s top_k=%d "
        "fk_expansion=%s max_retries=%d",
        request_id,
        payload.db,
        llm.tier,
        plan.model,
        payload.top_k,
        payload.fk_expansion,
        plan.max_retries,
    )
    trace = InternalTrace(
        request_id=request_id,
        db=payload.db,
        tier=llm.tier,
        dataset_kind="user_db" if target.connection is not None else "demo",
        connection_id=target.connection.id if target.connection is not None else None,
    )
    task = asyncio.create_task(
        asyncio.to_thread(
            run_pipeline,
            payload.question,
            payload.db,
            settings=_pipeline_settings(settings, payload, plan),
            trace=trace,
            api_key=llm.api_key,
            routing=routing,
            tier=llm.tier,
            user_id=user_id,
            connection_summary=target.connection,
            raw_db_url=target.db_url,
            metrics=state.metrics,
        )
    )
    try:
        # The shield keeps the task alive after a timeout: its thread can't be stopped.
        result = await asyncio.wait_for(
            asyncio.shield(task), timeout=settings.query_deadline_seconds
        )
    except Exception as error:
        elapsed_ms = (time.perf_counter() - started) * 1000
        if isinstance(error, TimeoutError) and not task.done():
            slots.release_when_done(task)
            raise _timeout_error(state, payload, target, trace, elapsed_ms, quota_left) from error
        if isinstance(error, _USER_DATABASE_ERRORS):
            if isinstance(error, DatabaseTimeoutError):
                state.metrics.increment("user_db_timeouts")
            api_error = connection_error(error, user_id=user_id, metrics=state.metrics)
            api_error.headers = {"X-RateLimit-Remaining": str(quota_left)}
            raise api_error from error
        execution_trace = getattr(error, "_execution_trace", None)
        if execution_trace is None and trace.has_stages():
            execution_trace = build_public_execution_trace(trace, finalize=True)
        raise provider_error(
            error,
            db=payload.db,
            tier=llm.tier,
            elapsed_ms=elapsed_ms,
            metrics=state.metrics,
            execution_trace=execution_trace,
            rate_limit_remaining=quota_left,
        ) from error

    logger.info(
        "query_completed request_id=%s db=%s tier=%s status=%s attempts=%d "
        "rows=%d duration_ms=%.0f",
        request_id,
        payload.db,
        llm.tier,
        result.status,
        result.attempts,
        len(result.rows),
        (time.perf_counter() - started) * 1000,
    )
    return result


def _pipeline_settings(settings: Settings, payload: QueryRequest, plan: ModelPlan) -> Settings:
    return settings.model_copy(
        update={
            "model_name": plan.model,
            "top_k": payload.top_k,
            "enable_fk_expansion": payload.fk_expansion,
            "max_retries": 1 + plan.max_retries,  # the pipeline counts the first attempt too
            "disable_self_correction": plan.max_retries == 0,
        }
    )


def _timeout_error(
    state: State,
    payload: QueryRequest,
    target: QueryTarget,
    trace: InternalTrace,
    elapsed_ms: float,
    quota_left: int,
) -> ApiError:
    state.metrics.increment("query_timeouts")
    if target.connection is not None:
        state.metrics.increment("user_db_timeouts")
    logger.warning(
        "query_timeout request_id=%s db=%s duration_ms=%.0f",
        get_request_id(),
        payload.db,
        elapsed_ms,
    )
    return ApiError(
        504,
        "Query timed out",
        code="query_timeout",
        headers={"X-RateLimit-Remaining": str(quota_left)},
        execution_trace=build_public_execution_trace(trace) if trace.has_stages() else None,
    )
