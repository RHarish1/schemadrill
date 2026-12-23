"""The ingestion queue: one row in `ingest_jobs` per ingestion.

A worker claims a job for LEASE_SECONDS at a time and keeps renewing it. If the worker dies, the
lease runs out and another worker claims the job. Each claim gets a new token, and a worker with an
old token can't change the job.

The caller commits. Transactions that write to both tables must write `tenant_connections` before
`ingest_jobs`, as deleting a connection does. In the other order, the two could deadlock.
"""

from dataclasses import dataclass
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.connections.ingest import TableDefinition

LEASE_SECONDS = 60
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = (10, 60)  # After the first and the second failed attempt.


class IngestInProgressError(Exception):
    def __init__(self, message: str = "This connection is already being ingested."):
        super().__init__(message)
        self.code = "ingest_in_progress"
        self.message = message


class LeaseLostError(Exception):
    """The job now belongs to another worker, or was deleted with its connection."""


@dataclass(frozen=True)
class ClaimedJob:
    id: UUID
    connection_id: UUID
    user_id: str
    lease_token: UUID
    attempts: int
    definitions: list[TableDefinition]


def add_job(
    connection: Connection,
    connection_id: UUID | str,
    user_id: str,
    definitions: list[TableDefinition],
) -> UUID:
    row = connection.execute(
        """
        INSERT INTO public.ingest_jobs (connection_id, user_id, definitions, tables_total)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (connection_id) WHERE status IN ('queued', 'running') DO NOTHING
        RETURNING id
        """,
        (connection_id, user_id, Jsonb(definitions), len(definitions)),
    ).fetchone()
    if row is None:
        raise IngestInProgressError()
    return row[0]


def claim_job(connection: Connection) -> ClaimedJob | None:
    """Take the oldest job that is due, or whose worker stopped renewing its lease.

    FOR UPDATE locks the chosen row. SKIP LOCKED makes other workers pass over a locked row and
    take the next one, so they never wait for each other or claim the same job.
    """
    row = connection.execute(
        """
        UPDATE public.ingest_jobs
        SET status = 'running',
            attempts = attempts + 1,
            tables_done = 0,
            lease_token = gen_random_uuid(),
            lease_expires_at = now() + make_interval(secs => %s)
        WHERE id = (
            SELECT id
            FROM public.ingest_jobs
            WHERE (status = 'queued' AND (run_after IS NULL OR run_after <= now()))
               OR (status = 'running' AND lease_expires_at <= now())
            ORDER BY created_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id, connection_id, user_id, lease_token, attempts, definitions
        """,
        (LEASE_SECONDS,),
    ).fetchone()
    if row is None:
        return None
    *fields, definitions = row
    return ClaimedJob(*fields, [TableDefinition(*definition) for definition in definitions])


def renew_lease(connection: Connection, job: ClaimedJob, tables_done: int) -> None:
    _update_own_job(
        connection,
        job,
        "lease_expires_at = now() + make_interval(secs => %s), tables_done = %s",
        (LEASE_SECONDS, tables_done),
    )


def release_job(connection: Connection, job: ClaimedJob) -> None:
    """Hand the job back when the server shuts down. That doesn't count as an attempt."""
    _update_own_job(
        connection,
        job,
        "status = 'queued', attempts = attempts - 1, run_after = NULL, "
        "lease_token = NULL, lease_expires_at = NULL",
    )


def finish_job(
    connection: Connection, job: ClaimedJob, embeddings: list[list[float]], ttl_hours: int
) -> None:
    """Replace the connection's embeddings and make it ready, all in the caller's transaction."""
    connection.execute(
        """
        UPDATE public.tenant_connections
        SET ingest_status = 'ready', table_count = %s, ingested_at = now(),
            expires_at = now() + make_interval(hours => %s)
        WHERE id = %s
        """,
        (len(embeddings), ttl_hours, job.connection_id),
    )
    _update_own_job(
        connection,
        job,
        "status = 'succeeded', tables_done = tables_total, definitions = NULL, error_code = NULL, "
        "lease_token = NULL, lease_expires_at = NULL, finished_at = now()",
    )
    connection.execute(
        "DELETE FROM public.tenant_schema_embeddings WHERE connection_id = %s",
        (job.connection_id,),
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO public.tenant_schema_embeddings
              (connection_id, user_id, schema_name, table_name, ddl, embedding)
            VALUES (%s, %s, %s, %s, %s, %s::vector)
            """,
            [
                (job.connection_id, job.user_id, *definition, embedding)
                for definition, embedding in zip(job.definitions, embeddings, strict=True)
            ],
        )


def fail_job(connection: Connection, job: ClaimedJob, error_code: str) -> bool:
    """Queue another attempt, or give up after the last one. Returns True if it gave up."""
    if job.attempts < MAX_ATTEMPTS:
        _update_own_job(
            connection,
            job,
            "status = 'queued', run_after = now() + make_interval(secs => %s), error_code = %s, "
            "lease_token = NULL, lease_expires_at = NULL",
            (RETRY_DELAY_SECONDS[job.attempts - 1], error_code),
        )
        return False
    connection.execute(
        "UPDATE public.tenant_connections SET ingest_status = 'failed' WHERE id = %s",
        (job.connection_id,),
    )
    _update_own_job(
        connection,
        job,
        "status = 'failed', attempts = %s, definitions = NULL, error_code = %s, "
        "lease_token = NULL, lease_expires_at = NULL, finished_at = now()",
        (MAX_ATTEMPTS, error_code),
    )
    return True


def seconds_until_due(connection: Connection) -> float | None:
    """How long until a retry is due or a lease runs out. None if no job is unfinished."""
    seconds = connection.execute(
        """
        SELECT extract(epoch FROM
                 min(CASE status WHEN 'queued' THEN coalesce(run_after, now())
                                 ELSE lease_expires_at END) - now()
               )::float
        FROM public.ingest_jobs
        WHERE status IN ('queued', 'running')
        """
    ).fetchone()[0]
    return None if seconds is None else max(seconds, 0.0)


def _update_own_job(
    connection: Connection, job: ClaimedJob, assignments: str, params: tuple = ()
) -> None:
    """Update the job only if this worker still holds it. Otherwise nothing may be saved."""
    updated = connection.execute(
        f"UPDATE public.ingest_jobs SET {assignments} "
        "WHERE id = %s AND lease_token = %s AND status = 'running'",
        (*params, job.id, job.lease_token),
    ).rowcount
    if not updated:
        raise LeaseLostError(f"Job {job.id} is no longer held by this worker")
