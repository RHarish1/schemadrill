"""The ingestion queue and its worker, against real PostgreSQL.

Fake cursors can't show two workers racing for one row. Set TEST_DATABASE_ADMIN_URL to a disposable
database to run this. Everything it creates is deleted with its test user.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
import pytest

from app.config import Settings
from app.connections import worker as worker_module
from app.connections.ingest import TableDefinition
from app.connections.jobs import (
    MAX_ATTEMPTS,
    IngestInProgressError,
    LeaseLostError,
    add_job,
    claim_job,
    fail_job,
    finish_job,
    release_job,
    renew_lease,
    seconds_until_due,
)
from app.connections.worker import IngestWorker
from app.reliability import ReliabilityMetrics
from app.tenant import ensure_tenant_schema, provision_user

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

DEFINITIONS = [
    TableDefinition("public", name, f"CREATE TABLE public.{name} (id int);") for name in "abc"
]


class Queue:
    """A test user's connections and jobs, seen from outside the code under test."""

    def __init__(self, database: psycopg.Connection, user_id: str) -> None:
        self.database, self.user_id = database, user_id

    def add_connection(self) -> str:
        return self.database.execute(
            """
            INSERT INTO public.tenant_connections
              (user_id, label, host, database, role_name, schemas, ingest_status, expires_at)
            VALUES (%s, 'Mine', 'h', 'db', 'reader', '{public}', 'running', now() + interval '1 h')
            RETURNING id
            """,
            (self.user_id,),
        ).fetchone()[0]

    def add_job(self, connection_id=None):
        return add_job(
            self.database, connection_id or self.add_connection(), self.user_id, DEFINITIONS
        )

    def job(self, job_id) -> tuple:
        return self.database.execute(
            "SELECT status, attempts, definitions IS NULL FROM public.ingest_jobs WHERE id = %s",
            (job_id,),
        ).fetchone()

    def connection_status(self, connection_id) -> str:
        return self.database.execute(
            "SELECT ingest_status FROM public.tenant_connections WHERE id = %s", (connection_id,)
        ).fetchone()[0]

    def embeddings(self, connection_id) -> dict[str, float]:
        """Table name to the first number of its embedding."""
        rows = self.database.execute(
            "SELECT table_name, (embedding::real[])[1] FROM public.tenant_schema_embeddings"
            " WHERE connection_id = %s ORDER BY table_name",
            (connection_id,),
        ).fetchall()
        return {name: round(value, 3) for name, value in rows}

    def end_waiting(self) -> None:
        """Pretend that enough time passed for every lease and retry delay."""
        self.database.execute(
            "UPDATE public.ingest_jobs SET run_after = NULL,"
            " lease_expires_at = lease_expires_at - interval '1 hour' WHERE user_id = %s",
            (self.user_id,),
        )

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.02)

    def wait_until_blocked(self, application_name: str) -> None:
        self.wait_for(
            lambda: self.database.execute(
                "SELECT 1 FROM pg_stat_activity"
                " WHERE application_name = %s AND wait_event_type = 'Lock'",
                (application_name,),
            ).fetchone()
        )


@pytest.fixture
def queue():
    user_id = f"queue-test-{uuid4()}"
    ensure_tenant_schema(ADMIN_URL)
    provision_user(user_id, Settings(_env_file=None, database_url=ADMIN_URL))
    with psycopg.connect(ADMIN_URL, autocommit=True) as database:
        try:
            yield Queue(database, user_id)
        finally:
            database.execute("DELETE FROM public.users WHERE user_id = %s", (user_id,))


@pytest.fixture
def make_worker():
    workers = []

    def make() -> IngestWorker:
        settings = Settings(_env_file=None, database_url=ADMIN_URL)
        workers.append(IngestWorker(settings, ReliabilityMetrics()))
        return workers[-1]

    yield make
    for worker in workers:
        worker.stop()


def _vectors(value: float) -> list[list[float]]:
    return [[value] * 384 for _ in DEFINITIONS]


# --- Claiming ---------------------------------------------------------------------------------


def test_a_second_worker_skips_a_job_that_is_being_claimed(queue):
    first, second = queue.add_job(), queue.add_job()
    with psycopg.connect(ADMIN_URL) as one, psycopg.connect(ADMIN_URL) as two:
        two.execute("SET statement_timeout = '3s'")

        assert claim_job(one).id == first
        assert claim_job(two).id == second  # The first claim hasn't been committed yet.
        assert claim_job(two) is None


def test_each_job_goes_to_exactly_one_of_many_workers(queue):
    jobs = {queue.add_job() for _ in range(24)}
    start_together = Barrier(8)

    def claim_all(_) -> list:
        claimed = []
        with psycopg.connect(ADMIN_URL, autocommit=True) as connection:
            start_together.wait()
            while len(claimed) < 24 and (job := claim_job(connection)):
                claimed.append(job.id)
        return claimed

    with ThreadPoolExecutor(8) as pool:
        claimed = [job for batch in pool.map(claim_all, range(8)) for job in batch]

    assert len(claimed) == 24
    assert set(claimed) == jobs


def test_a_connection_has_one_active_job_at_a_time(queue):
    connection_id = queue.add_connection()
    start_together = Barrier(5)

    def add(_) -> str:
        with psycopg.connect(ADMIN_URL) as connection:
            start_together.wait()
            try:
                add_job(connection, connection_id, queue.user_id, DEFINITIONS)
            except IngestInProgressError as error:
                return error.code
            return "added"

    with ThreadPoolExecutor(5) as pool:
        outcomes = sorted(pool.map(add, range(5)))

    assert outcomes == ["added"] + ["ingest_in_progress"] * 4


# --- Leases -----------------------------------------------------------------------------------


def test_a_dead_workers_job_is_claimed_again_only_after_its_lease(queue):
    job_id = queue.add_job()
    dead = claim_job(queue.database)

    assert claim_job(queue.database) is None
    assert 50 < seconds_until_due(queue.database) <= 60

    queue.end_waiting()
    replacement = claim_job(queue.database)
    assert (replacement.id, replacement.attempts) == (job_id, 2)
    assert replacement.lease_token != dead.lease_token
    assert replacement.definitions == DEFINITIONS


def test_a_worker_that_lost_its_lease_cannot_change_anything(queue):
    connection_id = queue.add_connection()
    job_id = queue.add_job(connection_id)
    late = claim_job(queue.database)
    queue.end_waiting()
    current = claim_job(queue.database)

    def refused(change, *args) -> None:
        with psycopg.connect(ADMIN_URL) as connection:
            with pytest.raises(LeaseLostError):
                change(connection, late, *args)
            connection.rollback()

    refused(renew_lease, 1)
    refused(finish_job, _vectors(0.1), 24)
    assert queue.job(job_id) == ("running", 2, False)
    assert queue.embeddings(connection_id) == {}

    with queue.database.transaction():
        finish_job(queue.database, current, _vectors(0.2), 24)
    refused(finish_job, _vectors(0.1), 24)
    refused(fail_job, "ingest_failed")
    refused(release_job)

    assert queue.job(job_id) == ("succeeded", 2, True)
    assert queue.connection_status(connection_id) == "ready"
    assert queue.embeddings(connection_id) == {"a": 0.2, "b": 0.2, "c": 0.2}


# --- Finishing and failing --------------------------------------------------------------------


def test_finishing_replaces_the_old_embeddings_and_restarts_the_expiry(queue):
    connection_id = queue.add_connection()
    for value in (0.1, 0.2):
        queue.add_job(connection_id)
        with queue.database.transaction():
            finish_job(queue.database, claim_job(queue.database), _vectors(value), 24)

    assert queue.embeddings(connection_id) == {"a": 0.2, "b": 0.2, "c": 0.2}
    tables, hours_left = queue.database.execute(
        "SELECT table_count, extract(epoch FROM expires_at - now()) / 3600"
        " FROM public.tenant_connections WHERE id = %s",
        (connection_id,),
    ).fetchone()
    assert tables == 3
    assert 23.9 < hours_left <= 24


def test_a_job_gives_up_after_three_attempts_and_can_be_queued_again(queue):
    connection_id = queue.add_connection()
    job_id = queue.add_job(connection_id)
    delays = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job = claim_job(queue.database)
        assert job.attempts == attempt
        with queue.database.transaction():
            gave_up = fail_job(queue.database, job, "ingest_failed")
        assert gave_up is (attempt == MAX_ATTEMPTS)
        if not gave_up:
            assert claim_job(queue.database) is None  # It waits before the next attempt.
            assert queue.connection_status(connection_id) == "running"
            delays.append(round(seconds_until_due(queue.database), -1))
            queue.end_waiting()

    assert delays == [10, 60]
    assert queue.job(job_id) == ("failed", 3, True)
    assert queue.connection_status(connection_id) == "failed"
    assert seconds_until_due(queue.database) is None

    queue.add_job(connection_id)
    assert claim_job(queue.database).attempts == 1


@pytest.mark.parametrize("deleted_first", [False, True])
def test_deleting_a_connection_while_its_job_is_saved_does_not_deadlock(queue, deleted_first):
    connection_id = queue.add_connection()
    job_id = queue.add_job(connection_id)
    job = claim_job(queue.database)

    def save() -> str:
        with psycopg.connect(ADMIN_URL, application_name=f"save-{job_id}") as connection:
            try:
                finish_job(connection, job, _vectors(0.1), 24)
            except LeaseLostError:
                connection.rollback()
                return "lost"
            return "saved"

    def delete() -> int:
        with psycopg.connect(ADMIN_URL, application_name=f"delete-{job_id}") as connection:
            return connection.execute(
                "DELETE FROM public.tenant_connections WHERE id = %s", (connection_id,)
            ).rowcount

    # Holding the job row stops both halfway, so each already has its first lock.
    order = [(save, "save"), (delete, "delete")]
    if deleted_first:
        order.reverse()
    with psycopg.connect(ADMIN_URL) as holder, ThreadPoolExecutor(2) as pool:
        holder.execute("SELECT 1 FROM public.ingest_jobs WHERE id = %s FOR UPDATE", (job_id,))
        results = {}
        for action, name in order:
            results[name] = pool.submit(action)
            queue.wait_until_blocked(f"{name}-{job_id}")
        holder.rollback()
        outcome = {name: result.result(timeout=10) for name, result in results.items()}

    assert outcome == {"save": "lost" if deleted_first else "saved", "delete": 1}
    assert queue.job(job_id) is None
    assert queue.embeddings(connection_id) == {}


# --- The worker -------------------------------------------------------------------------------


def test_the_worker_runs_waiting_jobs_and_wakes_for_new_ones(queue, make_worker, monkeypatch):
    monkeypatch.setattr(worker_module, "embed_passage", lambda text: [0.3] * 384)
    first, second = queue.add_connection(), queue.add_connection()
    first_job = queue.add_job(first)
    worker = make_worker()

    worker.wake()
    queue.wait_for(lambda: queue.job(first_job)[0] == "succeeded")
    second_job = queue.add_job(second)
    worker.wake()
    queue.wait_for(lambda: queue.job(second_job)[0] == "succeeded")

    for connection_id in (first, second):
        assert queue.connection_status(connection_id) == "ready"
        assert queue.embeddings(connection_id) == {"a": 0.3, "b": 0.3, "c": 0.3}


def test_the_worker_retries_when_the_delay_ends_without_being_woken(
    queue, make_worker, monkeypatch
):
    calls = []

    def fail_once(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("model failed")
        return [0.3] * 384

    monkeypatch.setattr(worker_module, "embed_passage", fail_once)
    monkeypatch.setattr("app.connections.jobs.RETRY_DELAY_SECONDS", (0.2, 0.2))
    job_id = queue.add_job()

    make_worker().wake()

    queue.wait_for(lambda: queue.job(job_id)[0] == "succeeded")
    assert queue.job(job_id) == ("succeeded", 2, True)


def test_the_worker_reports_progress_while_it_renews_the_lease(queue, make_worker, monkeypatch):
    third_table, go_on = Event(), Event()

    def embed(text):
        if "public.c " in text:
            third_table.set()
            go_on.wait(10)
        return [0.3] * 384

    monkeypatch.setattr(worker_module, "embed_passage", embed)
    monkeypatch.setattr(worker_module, "RENEW_EVERY_SECONDS", 0)
    job_id = queue.add_job()
    try:
        make_worker().wake()
        assert third_table.wait(10)
        progress = queue.database.execute(
            "SELECT tables_done, tables_total FROM public.ingest_jobs WHERE id = %s", (job_id,)
        ).fetchone()
    finally:
        go_on.set()

    assert progress == (2, 3)
    queue.wait_for(lambda: queue.job(job_id)[0] == "succeeded")


def test_stopping_the_worker_hands_its_job_back_at_once(queue, make_worker, monkeypatch):
    started, go_on = Event(), Event()

    def embed(text):
        started.set()
        go_on.wait(10)
        return [0.3] * 384

    monkeypatch.setattr(worker_module, "embed_passage", embed)
    job_id = queue.add_job()
    worker = make_worker()
    worker.wake()
    assert started.wait(10)

    with ThreadPoolExecutor(1) as pool:
        stopped = pool.submit(worker.stop)
        queue.wait_for(worker._stopping.is_set)
        go_on.set()
        stopped.result(timeout=10)

    assert queue.job(job_id) == ("queued", 0, False)
    assert claim_job(queue.database).id == job_id  # No lease or delay to wait for.
    worker.wake()
    assert not worker._thread.is_alive()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_waking_replaces_a_thread_that_died(queue, make_worker, monkeypatch):
    def die(text):
        raise SystemExit  # Not an Exception, so it ends the thread.

    monkeypatch.setattr(worker_module, "embed_passage", die)
    job_id = queue.add_job()
    worker = make_worker()
    worker.wake()
    queue.wait_for(lambda: queue.job(job_id)[1] == 1 and not worker._thread.is_alive())
    assert queue.job(job_id)[0] == "running"

    monkeypatch.setattr(worker_module, "embed_passage", lambda text: [0.3] * 384)
    queue.end_waiting()
    worker.wake()

    queue.wait_for(lambda: queue.job(job_id)[0] == "succeeded")
    assert queue.job(job_id)[1] == 2


def test_the_job_fails_if_the_last_attempts_worker_died(queue, make_worker):
    connection_id = queue.add_connection()
    job_id = queue.add_job(connection_id)
    for _ in range(MAX_ATTEMPTS):
        claim_job(queue.database)
        queue.end_waiting()
    worker = make_worker()

    worker.wake()

    queue.wait_for(lambda: queue.job(job_id)[0] == "failed")
    assert queue.job(job_id) == ("failed", 3, True)
    assert queue.connection_status(connection_id) == "failed"
    queue.wait_for(lambda: worker._metrics.snapshot().get("ingest_failures") == 1)


def test_a_database_error_does_not_end_the_worker(queue, make_worker, monkeypatch):
    monkeypatch.setattr(worker_module, "embed_passage", lambda text: [0.3] * 384)
    tried = Event()

    def unreachable(connection):
        tried.set()
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(worker_module, "claim_job", unreachable)
    job_id = queue.add_job()
    worker = make_worker()
    worker.wake()
    assert tried.wait(10)
    thread = worker._thread

    monkeypatch.setattr(worker_module, "claim_job", claim_job)
    worker.wake()

    queue.wait_for(lambda: queue.job(job_id)[0] == "succeeded")
    assert worker._thread is thread


# --- The table --------------------------------------------------------------------------------


def test_servers_starting_together_can_all_create_the_tables():
    name = f"setup_test_{uuid4().hex[:8]}"  # The race only exists while the tables don't.
    new_database_url = urlparse(ADMIN_URL)._replace(path=f"/{name}").geturl()
    start_together = Barrier(6)

    def create(_) -> None:
        start_together.wait()
        ensure_tenant_schema.__wrapped__(new_database_url)

    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            with psycopg.connect(new_database_url) as connection:
                connection.execute("CREATE EXTENSION vector")
            with ThreadPoolExecutor(6) as pool:
                list(pool.map(create, range(6)))
        finally:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_the_serving_role_cannot_read_jobs(queue):
    with psycopg.connect(ADMIN_URL) as connection:
        connection.execute("SET LOCAL ROLE schemadrill_readonly")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT 1 FROM public.ingest_jobs")
        connection.rollback()
