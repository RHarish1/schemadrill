import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from redis import asyncio as redis_asyncio

from app.api import account, connections, health, llm, query
from app.api.errors import install_error_handlers
from app.config import get_settings, reset_request_id, set_request_id
from app.connections import reap_expired_and_stale_connections
from app.connections.worker import IngestWorker
from app.db import close_pool
from app.embedding import get_embedding_model
from app.providers import ModelListCache
from app.redaction import install_log_redaction, remember_secrets
from app.reliability import InMemoryRateLimiter, RedisRateLimiter, ReliabilityMetrics

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    install_log_redaction()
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
    app.state.ingest_worker = IngestWorker(settings, app.state.metrics)
    app.state.ingest_worker.wake()
    yield
    await asyncio.to_thread(app.state.ingest_worker.stop)
    if app.state.redis is not None:
        await app.state.redis.aclose()
    close_pool()


app = FastAPI(title="SchemaDrill", version="0.8.1", lifespan=lifespan)
install_error_handlers(app)
for module in (health, account, llm, connections, query):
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
    with remember_secrets(request.headers):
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
                content={"detail": "Internal server error", "code": "internal_error"},
                headers={"X-Request-Id": request_id},
            )
        finally:
            reset_request_id(token)
    response.headers.setdefault("X-Request-Id", request_id)
    return response


frontend_directory = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if frontend_directory.is_dir():
    app.mount("/", StaticFiles(directory=frontend_directory, html=True), name="frontend")
