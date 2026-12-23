import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import AppSettings, SignedInUser, decoded_db_url_header
from app.api.errors import ApiError, connection_error
from app.config import Settings, get_request_id, reset_active_db_url, set_active_db_url
from app.connections import (
    ParsedConnectionInfo,
    TenantConnectionSummary,
    create_and_ingest_connection,
    delete_connection,
    inspect_connection,
    list_connections,
    parse_and_validate_db_url,
    reingest_connection,
)
from app.models import ConnectionResponse, CreateConnectionRequest
from app.services.quota import check_per_minute

logger = logging.getLogger(__name__)
router = APIRouter()


async def _limit_changes(request: Request, user_id: str, settings: Settings) -> None:
    limit = await check_per_minute(
        request.app.state,
        settings,
        f"conn_mutation:{user_id}",
        settings.connection_mutation_limit,
    )
    if limit is not None and not limit.allowed:
        raise ApiError(
            429,
            "Too many connection mutation requests. Please wait a minute and try again.",
            code="rate_limited",
            headers={"Retry-After": str(limit.retry_after)},
        )


@contextmanager
def _connection_errors(request: Request, user_id: str) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        raise connection_error(error, user_id=user_id, metrics=request.app.state.metrics) from error


@contextmanager
def _user_database(
    request: Request, user_id: str, settings: Settings
) -> Iterator[ParsedConnectionInfo]:
    """Validate X-DB-Url, and mark it active so log redaction knows it while the block runs."""
    db_url = decoded_db_url_header(request)
    token = set_active_db_url(db_url)
    try:
        with _connection_errors(request, user_id):
            yield parse_and_validate_db_url(db_url, settings=settings)
    finally:
        reset_active_db_url(token)


def _to_json(summary: TenantConnectionSummary) -> dict[str, object]:
    return ConnectionResponse(**summary.__dict__).model_dump(mode="json")


@router.post("/api/connections/inspect")
async def inspect_db_connection(
    request: Request, user: SignedInUser, settings: AppSettings
) -> Response:
    with _user_database(request, user.user_id, settings) as info:
        summaries = await asyncio.to_thread(inspect_connection, info, settings)
        return JSONResponse(
            content={
                "schemas": [
                    {"schema_name": s.schema_name, "table_count": s.table_count} for s in summaries
                ]
            }
        )


@router.post("/api/connections")
async def create_connection(
    request: Request, payload: CreateConnectionRequest, user: SignedInUser, settings: AppSettings
) -> Response:
    await _limit_changes(request, user.user_id, settings)
    with _user_database(request, user.user_id, settings) as info:
        summary = await asyncio.to_thread(
            create_and_ingest_connection,
            user.user_id,
            payload.label,
            payload.schemas,
            info,
            settings,
        )
        request.app.state.metrics.increment("connections_created")
        logger.info(
            "connection_created request_id=%s user_id=%s connection_id=%s host=%s tables=%d",
            get_request_id(),
            user.user_id,
            summary.id,
            summary.host,
            summary.table_count,
        )
        return JSONResponse(content=_to_json(summary))


@router.get("/api/connections")
async def list_user_connections(user: SignedInUser, settings: AppSettings) -> Response:
    summaries = await asyncio.to_thread(list_connections, user.user_id, settings)
    return JSONResponse(content=[_to_json(summary) for summary in summaries])


@router.post("/api/connections/{connection_id}/reingest")
async def reingest_user_connection(
    connection_id: str, request: Request, user: SignedInUser, settings: AppSettings
) -> Response:
    await _limit_changes(request, user.user_id, settings)
    with _user_database(request, user.user_id, settings) as info:
        summary = await asyncio.to_thread(
            reingest_connection, connection_id, user.user_id, info, settings
        )
        logger.info(
            "connection_reingested request_id=%s user_id=%s connection_id=%s tables=%d",
            get_request_id(),
            user.user_id,
            summary.id,
            summary.table_count,
        )
        return JSONResponse(content=_to_json(summary))


@router.delete("/api/connections/{connection_id}")
async def delete_user_connection(
    connection_id: str, request: Request, user: SignedInUser, settings: AppSettings
) -> Response:
    await _limit_changes(request, user.user_id, settings)
    with _connection_errors(request, user.user_id):
        await asyncio.to_thread(delete_connection, connection_id, user.user_id, settings)
        logger.info(
            "connection_deleted request_id=%s user_id=%s connection_id=%s",
            get_request_id(),
            user.user_id,
            connection_id,
        )
        return JSONResponse(content={"ok": True})
