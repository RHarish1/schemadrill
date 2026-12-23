import datetime
import logging
from dataclasses import dataclass
from uuid import UUID

import psycopg

from app.config import Settings, get_settings
from app.connections.ingest import TableDefinition, read_table_definitions
from app.connections.jobs import MAX_ATTEMPTS, IngestInProgressError, add_job
from app.connections.validate import (
    CredentialsError,
    ParsedConnectionInfo,
    SchemaTableSummary,
    connect_user_db,
    inspect_user_database,
    verify_readonly_role,
)

logger = logging.getLogger(__name__)


class ConnectionLimitError(Exception):
    def __init__(self, message: str = "Maximum number of connections reached"):
        super().__init__(message)
        self.code = "connection_limit"
        self.message = message


class ConnectionNotFoundError(Exception):
    def __init__(self, message: str = "Connection not found"):
        super().__init__(message)
        self.code = "not_found"
        self.message = message


class ConnectionMismatchError(Exception):
    def __init__(
        self, message: str = "Provided credentials do not match stored connection parameters"
    ):
        super().__init__(message)
        self.code = "connection_mismatch"
        self.message = message


class IdempotencyKeyReusedError(Exception):
    def __init__(
        self, message: str = "This Idempotency-Key was already used for a different connection."
    ):
        super().__init__(message)
        self.code = "idempotency_key_reused"
        self.message = message


@dataclass(frozen=True)
class TenantConnectionSummary:
    id: str
    label: str
    host: str
    database: str
    role_name: str
    schemas: list[str]
    ingest_status: str
    table_count: int
    ingested_at: datetime.datetime | None
    expires_at: datetime.datetime
    created_at: datetime.datetime
    is_expired: bool
    needs_credentials: bool = True
    job_id: str | None = None  # The unfinished ingestion job, if there is one.


@dataclass(frozen=True)
class IngestJobSummary:
    id: str
    connection_id: str
    status: str
    tables_done: int
    tables_total: int
    attempt: int
    max_attempts: int
    error_code: str | None
    created_at: datetime.datetime
    finished_at: datetime.datetime | None

    @property
    def is_active(self) -> bool:
        return self.status in ("queued", "running")


_SUMMARY_COLUMNS = """
    id, label, host, database, role_name, schemas, ingest_status, table_count, ingested_at,
    expires_at, created_at, expires_at <= now() AS is_expired, true AS needs_credentials,
    (SELECT job.id::text FROM public.ingest_jobs AS job
     WHERE job.connection_id = tenant_connections.id AND job.status IN ('queued', 'running'))
"""


def _summary(row: tuple) -> TenantConnectionSummary:
    connection_id, *fields = row
    return TenantConnectionSummary(str(connection_id), *fields)


def _require_uuid(value: str, not_found: str) -> None:
    try:
        UUID(value)
    except ValueError as error:
        raise ConnectionNotFoundError(not_found) from error


def reap_expired_and_stale_connections(settings: Settings | None = None) -> None:
    """
    On startup and opportunistically before mutations:
    - Mark 'running' connections without an unfinished job as 'failed'. Servers from before the job
      queue ingested inside the request and could leave these behind.
    - Delete expired connections. Embeddings and jobs cascade. A running one is being re-ingested,
      so it stays until its job ends.
    """
    settings = settings or get_settings()
    try:
        with psycopg.connect(settings.control_plane_database_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.tenant_connections
                    SET ingest_status = 'failed'
                    WHERE ingest_status = 'running'
                      AND created_at < now() - interval '5 minutes'
                      AND NOT EXISTS (
                        SELECT 1 FROM public.ingest_jobs AS job
                        WHERE job.connection_id = tenant_connections.id
                          AND job.status IN ('queued', 'running')
                      )
                    """
                )
                updated = cur.rowcount
                cur.execute(
                    """
                    DELETE FROM public.tenant_connections
                    WHERE expires_at < now() AND ingest_status <> 'running'
                    """
                )
                deleted = cur.rowcount
                if deleted > 0 or updated > 0:
                    logger.info(
                        "Reaped connections: deleted %d expired, marked %d stale running as failed",
                        deleted,
                        updated,
                    )
    except Exception as e:
        logger.warning("Reaper encountered error: %s", e)


def inspect_connection(
    info: ParsedConnectionInfo,
    settings: Settings | None = None,
) -> list[SchemaTableSummary]:
    """
    Connect to user DB, verify read-only, and inspect available schemas.
    Stores nothing.
    """
    settings = settings or get_settings()
    with connect_user_db(info, settings=settings) as user_conn:
        verify_readonly_role(user_conn, info.user, [], database=info.database)
        return inspect_user_database(user_conn)


def _check_connection_limit(
    connection: psycopg.Connection,
    user_id: str,
    settings: Settings,
    *,
    excluding: str | None = None,
) -> None:
    """Failed and expired connections don't count, so re-ingesting one checks the limit again."""
    count = connection.execute(
        """
        SELECT count(*)
        FROM public.tenant_connections
        WHERE user_id = %s
          AND id IS DISTINCT FROM %s::uuid
          AND (ingest_status = 'running' OR (ingest_status = 'ready' AND expires_at > now()))
        """,
        (user_id, excluding),
    ).fetchone()[0]
    if count >= settings.max_connections_per_user:
        raise ConnectionLimitError(
            f"Maximum limit of {settings.max_connections_per_user} connections reached. "
            "Delete an existing connection to add a new one."
        )


def _lock_user(connection: psycopg.Connection, user_id: str) -> None:
    """Make this user's other requests wait until this transaction ends.

    Without it, simultaneous requests can all count 2 connections and all add a third.
    """
    connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('tenant_connections:' || %s::text, 0))",
        (user_id,),
    )


def _find_earlier_attempt(
    connection: psycopg.Connection,
    user_id: str,
    idempotency_key: str | None,
    label: str,
    schemas: list[str],
    info: ParsedConnectionInfo,
) -> TenantConnectionSummary | None:
    """The connection this key already created, if any. The password is never compared."""
    if idempotency_key is None:
        return None
    row = connection.execute(
        f"""
        SELECT {_SUMMARY_COLUMNS} FROM public.tenant_connections
        WHERE user_id = %s AND idempotency_key = %s
        """,
        (user_id, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    earlier = _summary(row)
    if (
        earlier.label != label
        or set(earlier.schemas) != set(schemas)
        or not _is_same_database(earlier, info)
    ):
        raise IdempotencyKeyReusedError()
    return earlier


def _is_same_database(stored: TenantConnectionSummary, info: ParsedConnectionInfo) -> bool:
    return (
        stored.host.lower() == info.host.lower()
        and stored.database == info.database
        and stored.role_name == info.user
    )


def _read_definitions(
    info: ParsedConnectionInfo, schemas: list[str], settings: Settings
) -> list[TableDefinition]:
    """The only step of ingestion that uses the connection string."""
    with connect_user_db(info, settings=settings) as user_conn:
        verify_readonly_role(user_conn, info.user, schemas, database=info.database)
        return read_table_definitions(user_conn, schemas, settings)


def start_connection(
    user_id: str,
    label: str,
    schemas: list[str],
    info: ParsedConnectionInfo,
    settings: Settings | None = None,
    idempotency_key: str | None = None,
) -> tuple[TenantConnectionSummary, bool]:
    """Read the user's tables, then save the connection together with a job to embed them.

    Returns the connection and whether it is new. Repeating a request with the same key returns
    the first one's connection, even if the user has reached the limit since.
    """
    settings = settings or get_settings()
    reap_expired_and_stale_connections(settings)

    if not schemas:
        raise CredentialsError(
            "At least one schema must be selected for ingestion", code="db_credentials_rejected"
        )

    attempt = (user_id, idempotency_key, label, schemas, info)

    # Checked first without the lock, so these cases don't wake the user's database.
    with psycopg.connect(settings.control_plane_database_url) as admin_conn:
        if earlier := _find_earlier_attempt(admin_conn, *attempt):
            return earlier, False
        _check_connection_limit(admin_conn, user_id, settings)

    definitions = _read_definitions(info, schemas, settings)

    with psycopg.connect(settings.control_plane_database_url) as admin_conn:
        _lock_user(admin_conn, user_id)
        if earlier := _find_earlier_attempt(admin_conn, *attempt):
            return earlier, False
        _check_connection_limit(admin_conn, user_id, settings)
        connection_id = admin_conn.execute(
            """
            INSERT INTO public.tenant_connections (
              user_id, label, host, database, role_name, schemas, idempotency_key,
              ingest_status, expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'running', now() + make_interval(hours => %s))
            RETURNING id
            """,
            (
                user_id,
                label,
                info.host,
                info.database,
                info.user,
                schemas,
                idempotency_key,
                settings.connection_ttl_hours,
            ),
        ).fetchone()[0]
        add_job(admin_conn, connection_id, user_id, definitions)
        return _load_connection(admin_conn, str(connection_id), user_id), True


def list_connections(
    user_id: str, settings: Settings | None = None
) -> list[TenantConnectionSummary]:
    settings = settings or get_settings()
    reap_expired_and_stale_connections(settings)
    with psycopg.connect(settings.control_plane_database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_SUMMARY_COLUMNS}
                FROM public.tenant_connections
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            return [_summary(row) for row in cur.fetchall()]


def _load_connection(
    connection: psycopg.Connection, connection_id: str, user_id: str
) -> TenantConnectionSummary:
    row = connection.execute(
        f"SELECT {_SUMMARY_COLUMNS} FROM public.tenant_connections WHERE id = %s AND user_id = %s",
        (connection_id, user_id),
    ).fetchone()
    if row is None:
        raise ConnectionNotFoundError("Connection not found")
    return _summary(row)


def get_connection(
    connection_id: str,
    user_id: str,
    settings: Settings | None = None,
) -> TenantConnectionSummary:
    """Load a connection by (id, user_id) without reaping, else raise ConnectionNotFoundError."""
    settings = settings or get_settings()
    _require_uuid(connection_id, "Connection not found")
    with psycopg.connect(settings.control_plane_database_url) as conn:
        return _load_connection(conn, connection_id, user_id)


def start_reingest(
    connection_id: str,
    user_id: str,
    info: ParsedConnectionInfo,
    settings: Settings | None = None,
) -> TenantConnectionSummary:
    """Read the tables again and queue a job. The old embeddings stay until it succeeds.

    This doesn't reap first, because that would delete the expired connection it should renew.
    """
    settings = settings or get_settings()
    stored = get_connection(connection_id, user_id, settings)
    if not _is_same_database(stored, info):
        raise ConnectionMismatchError(
            "Provided credentials do not match stored connection host, database, or role."
        )
    # Checked again below. Doing it here too avoids waking the user's database for nothing.
    if stored.job_id is not None:
        raise IngestInProgressError()

    definitions = _read_definitions(info, stored.schemas, settings)

    with psycopg.connect(settings.control_plane_database_url) as admin_conn:
        _lock_user(admin_conn, user_id)
        _check_connection_limit(admin_conn, user_id, settings, excluding=connection_id)
        updated = admin_conn.execute(
            """
            UPDATE public.tenant_connections SET ingest_status = 'running'
            WHERE id = %s AND user_id = %s
            """,
            (connection_id, user_id),
        ).rowcount
        if not updated:
            raise ConnectionNotFoundError("Connection not found")
        add_job(admin_conn, connection_id, user_id, definitions)
        return _load_connection(admin_conn, connection_id, user_id)


def get_ingest_job(job_id: str, user_id: str, settings: Settings | None = None) -> IngestJobSummary:
    settings = settings or get_settings()
    _require_uuid(job_id, "Ingestion job not found")
    with psycopg.connect(settings.control_plane_database_url) as conn:
        row = conn.execute(
            """
            SELECT id::text, connection_id::text, status, tables_done, tables_total,
                   -- A queued job shows the attempt it is waiting for.
                   least(attempts + (status = 'queued')::int, %(max)s), %(max)s::int,
                   error_code, created_at, finished_at
            FROM public.ingest_jobs
            WHERE id = %(id)s AND user_id = %(user)s
            """,
            {"id": job_id, "user": user_id, "max": MAX_ATTEMPTS},
        ).fetchone()
    if row is None:
        raise ConnectionNotFoundError("Ingestion job not found")
    return IngestJobSummary(*row)


def delete_connection(
    connection_id: str,
    user_id: str,
    settings: Settings | None = None,
) -> bool:
    settings = settings or get_settings()
    _require_uuid(connection_id, "Connection not found")
    with psycopg.connect(settings.control_plane_database_url) as admin_conn:
        with admin_conn.cursor() as cur:
            # Delete connection row. Embeddings cascade via foreign key constraint.
            cur.execute(
                """
                DELETE FROM public.tenant_connections
                WHERE id = %s AND user_id = %s
                RETURNING id
                """,
                (connection_id, user_id),
            )
            deleted = cur.fetchone() is not None
        admin_conn.commit()

    if not deleted:
        raise ConnectionNotFoundError("Connection not found")
    return True
