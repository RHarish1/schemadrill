import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr
from redis import asyncio as redis_asyncio

from app.api import account, connections, health, llm
from app.api.deps import AppSettings, LlmHeaders, SignedInUser
from app.api.errors import ApiError, api_error_handler, connection_error, provider_error
from app.config import (
    get_request_id,
    get_settings,
    reset_active_llm_key,
    reset_request_id,
    set_active_llm_key,
    set_request_id,
)
from app.connections import (
    ConnectionMismatchError,
    ConnectionNotFoundError,
    CredentialsError,
    DatabaseTimeoutError,
    DatabaseUnreachableError,
    TenantConnectionSummary,
    get_connection,
    reap_expired_and_stale_connections,
)
from app.db import close_pool
from app.embedding import get_embedding_model
from app.llm_client import ModelRoutingState
from app.models import (
    QueryRequest,
    QueryResult,
)
from app.pipeline import run_pipeline
from app.providers import (
    ModelListCache,
)
from app.reliability import (
    InMemoryRateLimiter,
    RedisRateLimiter,
    ReliabilityMetrics,
)
from app.services.models import allowed_models, find_provider
from app.tenant import user_has_dataset
from app.trace import InternalTrace, build_public_execution_trace

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.query_slots = asyncio.Semaphore(settings.max_concurrent_queries)
    app.state.user_db_semaphores = {}
    app.state.metrics = ReliabilityMetrics()
    app.state.rate_limiter = InMemoryRateLimiter()
    app.state.model_cache = ModelListCache()
    app.state.redis = None
    if settings.redis_url:
        client = redis_asyncio.from_url(settings.redis_url, decode_responses=True)
        app.state.redis = client
        app.state.rate_limiter = RedisRateLimiter(client)
    if settings.preload_embedding_model:
        logger.info("embedding_model_preload_started model=%s", settings.embedding_model)
        await asyncio.to_thread(get_embedding_model)
        logger.info("embedding_model_preload_completed model=%s", settings.embedding_model)
    reap_expired_and_stale_connections(settings)
    yield
    if app.state.redis is not None:
        await app.state.redis.aclose()
    close_pool()


app = FastAPI(title="SchemaDrill", version="0.8.1", lifespan=lifespan)
app.add_exception_handler(ApiError, api_error_handler)
for module in (health, account, llm, connections):
    app.include_router(module.router)


def _derive_request_id(request: Request) -> str:
    explicit = request.headers.get("X-Request-Id", "").strip()
    if explicit:
        return explicit[:64]
    cloud_trace = request.headers.get("X-Cloud-Trace-Context", "").strip()
    if cloud_trace:
        trace_id = cloud_trace.split("/", 1)[0].strip()
        if trace_id:
            return trace_id[:32]
    return uuid.uuid4().hex[:12]


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    request_id = _derive_request_id(request)
    token = set_request_id(request_id)
    try:
        response = await call_next(request)
    except Exception as error:
        logger.exception(
            "unhandled_request_error request_id=%s method=%s path=%s error_type=%s",
            request_id,
            request.method,
            request.url.path,
            type(error).__name__,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
            headers={"X-Request-Id": request_id},
        )
    finally:
        reset_request_id(token)
    response.headers.setdefault("X-Request-Id", request_id)
    return response


_FREE_TIER_EXHAUSTED_DETAIL = (
    "Free tier limit reached. Add your own Gemini API key in Settings to continue "
    "with your own quota."
)


@app.post("/query", response_model=QueryResult)
async def query(
    request: Request,
    payload: QueryRequest,
    response: Response,
    user: SignedInUser,
    settings: AppSettings,
    llm_headers: LlmHeaders,
) -> QueryResult | JSONResponse:
    request_id = get_request_id()
    user_id = user.user_id
    api_key = llm_headers.api_key
    tier = llm_headers.tier

    conn_summary: TenantConnectionSummary | None = None
    raw_db_url: SecretStr | None = None
    if payload.connection_id is not None:
        if tier == "free" and not settings.allow_free_tier_on_user_db:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "byok_required",
                    "detail": (
                        "Bring your own API key (BYOK) in Settings to query your own "
                        "Neon database."
                    ),
                },
            )
        raw_db_header = (request.headers.get("X-DB-Url") or "").strip()
        if not raw_db_header:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "db_credentials_required",
                    "detail": "Missing X-DB-Url header",
                },
            )
        raw_db_url = SecretStr(raw_db_header)
        try:
            conn_summary = await asyncio.to_thread(
                get_connection, payload.connection_id, user_id, settings
            )
        except ConnectionNotFoundError:
            return JSONResponse(
                status_code=404,
                content={"code": "not_found", "detail": "Connection not found"},
            )
        if conn_summary.ingest_status != "ready":
            return JSONResponse(
                status_code=409,
                content={
                    "code": "connection_not_ready",
                    "detail": (
                        f"Connection status is '{conn_summary.ingest_status}', expected 'ready'."
                    ),
                },
            )
        if conn_summary.is_expired:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "schema_stale",
                    "detail": "Connection schema has expired. Please re-ingest this connection.",
                },
            )
        if payload.db not in conn_summary.schemas:
            return JSONResponse(
                status_code=404,
                content={"code": "not_found", "detail": "Schema not found in this connection"},
            )
    else:
        if not user_has_dataset(user_id, payload.db, settings):
            raise HTTPException(status_code=404, detail="Dataset not found")

    key_token = set_active_llm_key(api_key)
    try:
        provider = None
        if tier == "byok" or llm_headers.provider_specified:
            provider = find_provider(llm_headers.provider_name)

        application = request.app
        remaining_quota: int
        if tier == "free":
            today_key = datetime.now(UTC).strftime("%Y%m%d")
            free_buckets = (
                (f"free:hour:{user_id}", settings.free_tier_hourly_limit, 3600),
                (f"free:day:{user_id}", settings.free_tier_daily_limit, 86400),
                (f"free:global:{today_key}", settings.free_tier_global_daily_limit, 86400),
            )
            bucket_results = []
            blocked = None
            try:
                for bucket_key, limit, window in free_buckets:
                    res = await application.state.rate_limiter.check(
                        bucket_key,
                        limit,
                        window,
                    )
                    bucket_results.append(res)
                    if not res.allowed:
                        blocked = res
                        break
            except Exception as error:
                logger.warning(
                    "rate_limiter_unavailable request_id=%s tier=free error_type=%s",
                    request_id,
                    type(error).__name__,
                )
                raise HTTPException(status_code=503, detail="Rate limiter unavailable") from error

            if blocked is not None:
                application.state.metrics.increment("free_tier_rejections")
                application.state.metrics.increment("rate_limit_rejections")
                logger.info("free_tier_rate_limit_rejected request_id=%s", request_id)
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": _FREE_TIER_EXHAUSTED_DETAIL,
                        "code": "free_tier_exhausted",
                    },
                    headers={
                        "Retry-After": str(blocked.retry_after),
                        "X-RateLimit-Remaining": "0",
                    },
                )
            remaining_quota = min(res.remaining for res in bucket_results)
        else:
            try:
                byok_result = await application.state.rate_limiter.check(
                    f"byok:{user_id}",
                    settings.byok_rate_limit_per_minute,
                    60,
                )
            except Exception as error:
                logger.warning(
                    "rate_limiter_unavailable request_id=%s tier=byok error_type=%s",
                    request_id,
                    type(error).__name__,
                )
                if not settings.redis_fail_open:
                    raise HTTPException(
                        status_code=503, detail="Rate limiter unavailable"
                    ) from error
                remaining_quota = settings.byok_rate_limit_per_minute
                byok_result = None
            if byok_result is not None:
                if not byok_result.allowed:
                    application.state.metrics.increment("rate_limit_rejections")
                    logger.info("byok_rate_limit_rejected request_id=%s", request_id)
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Rate limit exceeded"},
                        headers={
                            "Retry-After": str(byok_result.retry_after),
                            "X-RateLimit-Remaining": "0",
                        },
                    )
                remaining_quota = byok_result.remaining

        response.headers["X-RateLimit-Remaining"] = str(remaining_quota)

        if tier == "free":
            if payload.model is not None or payload.fallback_model is not None:
                raise HTTPException(
                    status_code=400,
                    detail="Model selection requires your own API key.",
                )
            selected_model = settings.free_tier_model or settings.model_name
            selected_fallback = None
            effective_max_retries = min(payload.max_retries, settings.free_tier_max_retries)
            provider_max_attempts = settings.free_tier_provider_max_attempts
        else:
            assert api_key is not None and provider is not None
            effective_max_retries = payload.max_retries
            provider_max_attempts = settings.provider_max_attempts
            if payload.model is not None or payload.fallback_model is not None:
                try:
                    models = await allowed_models(application.state, settings, provider, api_key)
                except ApiError as error:
                    if error.code == "invalid_llm_key":
                        error.headers = {"X-RateLimit-Remaining": str(remaining_quota)}
                    raise
                allowed_ids = {m.id for m in models}
                if payload.model is not None and payload.model not in allowed_ids:
                    raise HTTPException(
                        status_code=400,
                        detail="Selected model is not available for your API key.",
                    )
                if payload.fallback_model is not None and payload.fallback_model not in allowed_ids:
                    raise HTTPException(
                        status_code=400,
                        detail="Selected fallback model is not available for your API key.",
                    )
            selected_model = payload.model or settings.model_name
            selected_fallback = (
                payload.fallback_model
                if payload.fallback_model and payload.fallback_model != selected_model
                else None
            )

        user_db_sem: asyncio.Semaphore | None = None
        user_db_slot_held = False
        if conn_summary is not None:
            sem_map = application.state.user_db_semaphores
            user_db_sem = sem_map.get(user_id)
            if user_db_sem is None:
                user_db_sem = asyncio.Semaphore(settings.max_concurrent_user_db_queries_per_user)
                sem_map[user_id] = user_db_sem
            try:
                await asyncio.wait_for(
                    user_db_sem.acquire(),
                    timeout=settings.concurrency_wait_seconds,
                )
            except TimeoutError as error:
                application.state.metrics.increment("concurrency_rejections")
                logger.info("user_db_concurrency_rejected request_id=%s", request_id)
                raise HTTPException(
                    status_code=503,
                    detail="Too many concurrent queries for your database",
                ) from error
            user_db_slot_held = True

        try:
            await asyncio.wait_for(
                application.state.query_slots.acquire(),
                timeout=settings.concurrency_wait_seconds,
            )
        except TimeoutError as error:
            if user_db_slot_held and user_db_sem is not None:
                user_db_sem.release()
            application.state.metrics.increment("concurrency_rejections")
            logger.info("query_concurrency_rejected request_id=%s", request_id)
            raise HTTPException(status_code=503, detail="Query capacity is busy") from error

        slot_held = True
        started = time.perf_counter()
        deadline = time.monotonic() + settings.query_deadline_seconds
        effective_attempt_budget = 1 + effective_max_retries
        effective_settings = settings.model_copy(
            update={
                "model_name": selected_model,
                "top_k": payload.top_k,
                "enable_fk_expansion": payload.fk_expansion,
                "max_retries": effective_attempt_budget,
                "disable_self_correction": effective_max_retries == 0,
            }
        )
        routing = ModelRoutingState(
            provider_name=llm_headers.provider_name,
            model_name=selected_model,
            fallback_model=selected_fallback,
            max_total_provider_calls=settings.max_total_provider_calls,
            provider_max_attempts=provider_max_attempts,
            deadline=deadline,
        )
        logger.info(
            "query_started request_id=%s db=%s tier=%s model=%s top_k=%d "
            "fk_expansion=%s max_retries=%d",
            request_id,
            payload.db,
            tier,
            selected_model,
            payload.top_k,
            payload.fk_expansion,
            effective_max_retries,
        )
        internal_trace = InternalTrace(
            request_id=request_id,
            db=payload.db,
            tier=tier,
            dataset_kind="user_db" if conn_summary is not None else "demo",
            connection_id=conn_summary.id if conn_summary is not None else None,
        )
        task = asyncio.create_task(
            asyncio.to_thread(
                run_pipeline,
                payload.question,
                payload.db,
                settings=effective_settings,
                trace=internal_trace,
                api_key=api_key,
                routing=routing,
                tier=tier,
                user_id=user_id,
                connection_summary=conn_summary,
                raw_db_url=raw_db_url,
                metrics=application.state.metrics,
            )
        )
        try:
            result = await asyncio.wait_for(
                asyncio.shield(task),
                timeout=settings.query_deadline_seconds,
            )
        except Exception as error:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if isinstance(error, TimeoutError) and not task.done():
                application.state.metrics.increment("query_timeouts")
                if conn_summary is not None:
                    application.state.metrics.increment("user_db_timeouts")
                logger.warning(
                    "query_timeout request_id=%s db=%s duration_ms=%.0f",
                    request_id,
                    payload.db,
                    elapsed_ms,
                )
                task.add_done_callback(lambda _: application.state.query_slots.release())
                slot_held = False
                if user_db_slot_held and user_db_sem is not None:
                    task.add_done_callback(lambda _, s=user_db_sem: s.release())
                    user_db_slot_held = False
                timeout_trace = (
                    build_public_execution_trace(internal_trace)
                    if internal_trace.has_stages()
                    else None
                )
                raise ApiError(
                    504,
                    "Query timed out",
                    headers={"X-RateLimit-Remaining": str(remaining_quota)},
                    execution_trace=timeout_trace,
                ) from error

            if isinstance(
                error,
                (
                    CredentialsError,
                    ConnectionMismatchError,
                    DatabaseUnreachableError,
                    DatabaseTimeoutError,
                ),
            ):
                if isinstance(error, DatabaseTimeoutError):
                    application.state.metrics.increment("user_db_timeouts")
                api_error = connection_error(
                    error, user_id=user_id, metrics=application.state.metrics
                )
                api_error.headers = {"X-RateLimit-Remaining": str(remaining_quota)}
                raise api_error from error

            execution_trace = getattr(error, "_execution_trace", None)
            if execution_trace is None and internal_trace.has_stages():
                execution_trace = build_public_execution_trace(internal_trace, finalize=True)
            raise provider_error(
                error,
                db=payload.db,
                tier=tier,
                elapsed_ms=elapsed_ms,
                metrics=application.state.metrics,
                execution_trace=execution_trace,
                rate_limit_remaining=remaining_quota,
            ) from error
        finally:
            if slot_held:
                application.state.query_slots.release()
            if user_db_slot_held and user_db_sem is not None:
                user_db_sem.release()

        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "query_completed request_id=%s db=%s tier=%s status=%s attempts=%d "
            "rows=%d duration_ms=%.0f",
            request_id,
            payload.db,
            tier,
            result.status,
            result.attempts,
            len(result.rows),
            elapsed_ms,
        )
        return result
    finally:
        reset_active_llm_key(key_token)


frontend_directory = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if frontend_directory.is_dir():
    app.mount("/", StaticFiles(directory=frontend_directory, html=True), name="frontend")
