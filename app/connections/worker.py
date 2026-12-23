"""Runs queued ingestion jobs in one background thread per server.

The thread doesn't poll. It sleeps until `wake()` is called or a retry or lease is due, so an idle
server leaves the database alone.
"""

import logging
import time
from threading import Event, Lock, Thread

import psycopg

from app.config import Settings
from app.connections.jobs import (
    MAX_ATTEMPTS,
    ClaimedJob,
    LeaseLostError,
    claim_job,
    fail_job,
    finish_job,
    release_job,
    renew_lease,
    seconds_until_due,
)
from app.embedding import embed_passage
from app.reliability import ReliabilityMetrics
from app.tenant import ensure_tenant_schema

logger = logging.getLogger(__name__)

RENEW_EVERY_SECONDS = 5.0
MIN_WAIT_SECONDS = 1.0
FIRST_ERROR_WAIT_SECONDS = 60.0
MAX_ERROR_WAIT_SECONDS = 3600.0


class IngestWorker:
    def __init__(self, settings: Settings, metrics: ReliabilityMetrics) -> None:
        self._database_url = settings.control_plane_database_url
        self._ttl_hours = settings.connection_ttl_hours
        self._metrics = metrics
        self._thread: Thread | None = None
        self._thread_lock = Lock()
        self._wake = Event()
        self._stopping = Event()

    def wake(self) -> None:
        """Look for jobs now. Starts the thread if it isn't running."""
        with self._thread_lock:
            if self._stopping.is_set():
                return
            self._wake.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = Thread(target=self._run, name="ingest-worker", daemon=True)
                self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Finish the current table, hand the job back and end the thread."""
        with self._thread_lock:
            self._stopping.set()
            self._wake.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _run(self) -> None:
        errors = 0
        while not self._stopping.is_set():
            # Cleared before looking, so a wake() during the work means another look afterwards.
            self._wake.clear()
            try:
                wait = self._run_due_jobs()
                errors = 0
            except Exception as error:
                # Usually our database is unreachable. A job in progress is retried after its lease.
                wait = min(FIRST_ERROR_WAIT_SECONDS * 2**errors, MAX_ERROR_WAIT_SECONDS)
                errors += 1
                logger.warning(
                    "ingest_worker_error error_type=%s retry_in=%.0f", type(error).__name__, wait
                )
            if not self._stopping.is_set():
                self._wake.wait(wait)

    def _run_due_jobs(self) -> float | None:
        """Run every job that is due. Returns the seconds until the next one, if there is one."""
        # Deploys don't run SQL, and this can start before the first request creates the tables.
        ensure_tenant_schema(self._database_url)
        while not self._stopping.is_set():
            with psycopg.connect(self._database_url) as connection:
                job = claim_job(connection)
                if job is None:
                    seconds = seconds_until_due(connection)
                    return None if seconds is None else max(seconds, MIN_WAIT_SECONDS)
            self._run_job(job)
        return None

    def _run_job(self, job: ClaimedJob) -> None:
        try:
            if job.attempts > MAX_ATTEMPTS:
                # The last attempt's worker died, so nobody was left to mark the job failed.
                self._fail(job, "ingest_interrupted")
                return
            embeddings = self._embed(job)
            if embeddings is None:
                with psycopg.connect(self._database_url) as connection:
                    release_job(connection, job)
                logger.info("ingest_job_released job_id=%s", job.id)
                return
            with psycopg.connect(self._database_url) as connection:
                finish_job(connection, job, embeddings, self._ttl_hours)
            logger.info("ingest_job_succeeded job_id=%s tables=%d", job.id, len(embeddings))
        except LeaseLostError:
            logger.warning("ingest_job_lease_lost job_id=%s", job.id)
        except psycopg.OperationalError:
            raise
        except Exception:
            logger.exception("ingest_job_attempt_failed job_id=%s", job.id)
            try:
                self._fail(job, "ingest_failed")
            except LeaseLostError:
                logger.warning("ingest_job_lease_lost job_id=%s", job.id)

    def _embed(self, job: ClaimedJob) -> list[list[float]] | None:
        """Embed every table, renewing the lease on the way. None if the server is stopping.

        No database connection is held here, because an idle one could be dropped.
        """
        embeddings = []
        renewed_at = time.monotonic()
        for definition in job.definitions:
            if self._stopping.is_set():
                return None
            embeddings.append(embed_passage(definition.ddl))
            if time.monotonic() - renewed_at >= RENEW_EVERY_SECONDS:
                with psycopg.connect(self._database_url) as connection:
                    renew_lease(connection, job, len(embeddings))
                renewed_at = time.monotonic()
        return embeddings

    def _fail(self, job: ClaimedJob, error_code: str) -> None:
        with psycopg.connect(self._database_url) as connection:
            gave_up = fail_job(connection, job, error_code)
        if gave_up:
            self._metrics.increment("ingest_failures")
        logger.warning(
            "ingest_job_failed job_id=%s attempt=%d gave_up=%s code=%s",
            job.id,
            job.attempts,
            gave_up,
            error_code,
        )
