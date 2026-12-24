"""Connecting and re-ingesting a user's database through the API, with real PostgreSQL.

The same server plays both SchemaDrill's database and the user's. Set TEST_DATABASE_ADMIN_URL to a
disposable database to run these. Everything they create is deleted or rolled back.
"""

import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlparse
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.deps import app_settings, signed_in_user
from app.config import Settings
from app.connections import ParsedConnectionInfo, TooManyTablesError
from app.connections import worker as worker_module
from app.connections.ingest import MAX_DDL_SIZE_BYTES, read_table_definitions
from app.connections.jobs import MAX_ATTEMPTS, claim_job, fail_job
from app.connections.worker import IngestWorker
from app.main import app
from app.models import AuthenticatedUser
from app.retrieval import TenantPgVectorRetrievalProvider
from app.tenant import provision_user

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

PASSWORD = "s3cret-Passw0rd"


class Account:
    """A signed-in user whose database has two schemas with one table each."""

    def __init__(self, client: TestClient, admin: psycopg.Connection, name: str) -> None:
        self.client, self.admin, self.name = client, admin, name
        self.schemas = [f"{name}_a", f"{name}_b"]
        self.db_url = f"postgresql://{name}:{PASSWORD}@h.neon.tech/db"

    def connect(self, label="Mine"):
        return self.client.post(
            "/api/connections",
            headers={"X-DB-Url": quote(self.db_url, safe="")},
            json={"label": label, "schemas": self.schemas},
        )

    def reingest(self, connection_id):
        return self.client.post(
            f"/api/connections/{connection_id}/reingest",
            headers={"X-DB-Url": quote(self.db_url, safe="")},
        )

    def connections(self) -> list[dict]:
        return self.client.get("/api/connections").json()

    def finish_job(self, response) -> dict:
        """Follow the Location header until the job ends, as the page does."""
        deadline = time.monotonic() + 10
        while True:
            job = self.client.get(response.headers["Location"]).json()
            if job["status"] in ("succeeded", "failed"):
                return job
            assert time.monotonic() < deadline, job
            time.sleep(0.05)

    def fail_job(self) -> None:
        """Use up every attempt of the oldest waiting job."""
        for _ in range(MAX_ATTEMPTS):
            with self.admin.transaction():
                fail_job(self.admin, claim_job(self.admin), "ingest_failed")
            self.admin.execute(
                "UPDATE public.ingest_jobs SET run_after = NULL WHERE user_id = %s", (self.name,)
            )

    def set_connection(self, connection_id, assignment: str) -> None:
        self.admin.execute(
            f"UPDATE public.tenant_connections SET {assignment} WHERE id = %s", (connection_id,)
        )


@pytest.fixture
def account(monkeypatch):
    """Without a worker, so that tests decide what happens to a job."""
    name = f"ingest_test_{uuid4().hex[:8]}"
    url = urlparse(ADMIN_URL)
    info = ParsedConnectionInfo(
        host=url.hostname,
        port=url.port or 5432,
        database=url.path.lstrip("/"),
        user=name,
        password=PASSWORD,
        resolved_ip=socket.gethostbyname(url.hostname),
        is_pooler=False,
    )
    settings = Settings(
        _env_file=None,
        database_url=ADMIN_URL,
        preload_embedding_model=False,
        allow_private_db_hosts_for_tests=True,
        connection_mutation_limit=1000,
        rate_limit_requests=1000,
    )
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.connections.parse_and_validate_db_url", lambda *a, **k: info)
    monkeypatch.setattr(worker_module, "embed_passage", lambda text: [0.1] * 384)
    monkeypatch.setitem(app.dependency_overrides, app_settings, lambda: settings)
    monkeypatch.setitem(
        app.dependency_overrides, signed_in_user, lambda: AuthenticatedUser(user_id=name)
    )
    provision_user(name, settings)
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        try:
            admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{PASSWORD}'")
            for schema in (f"{name}_a", f"{name}_b"):
                admin.execute(f"CREATE SCHEMA {schema}")
                admin.execute(f"CREATE TABLE {schema}.item (id int)")
                admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {name}")
                admin.execute(f"GRANT SELECT ON {schema}.item TO {name}")
            with TestClient(app) as client:
                yield Account(client, admin, name)
        finally:
            for schema in (f"{name}_a", f"{name}_b"):
                admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            admin.execute(f"DROP ROLE IF EXISTS {name}")
            admin.execute("DELETE FROM public.users WHERE user_id = %s", (name,))


@pytest.fixture
def real_worker(monkeypatch):
    monkeypatch.setattr("app.main.IngestWorker", IngestWorker)


# --- The normal path --------------------------------------------------------------------------


def test_connecting_answers_202_and_the_worker_finishes(real_worker, account):
    response = account.connect()
    created = response.json()

    assert response.status_code == 202
    assert response.headers["Location"] == f"/api/ingest-jobs/{created['job_id']}"
    assert (created["ingest_status"], created["ingested_at"]) == ("running", None)

    job = account.finish_job(response)
    assert job["connection_id"] == created["id"]
    assert (job["status"], job["tables_done"], job["tables_total"]) == ("succeeded", 2, 2)
    [connection] = account.connections()
    assert (connection["ingest_status"], connection["table_count"]) == ("ready", 2)
    assert connection["job_id"] is None

    again = account.reingest(created["id"])
    assert again.status_code == 202
    assert again.json()["job_id"] != created["job_id"]
    assert account.finish_job(again)["status"] == "succeeded"


def test_the_database_never_receives_the_connection_string(account):
    created = account.connect().json()

    for table, column in (("tenant_connections", "id"), ("ingest_jobs", "connection_id")):
        [(row,)] = account.admin.execute(
            f"SELECT to_jsonb(t)::text FROM public.{table} AS t WHERE {column} = %s",
            (created["id"],),
        ).fetchall()
        assert f"{account.name}_a" in row  # The right row, with its schemas or definitions.
        assert PASSWORD not in row
        assert "postgresql://" not in row


def test_progress_shows_the_attempt_that_is_waiting(account):
    response = account.connect()

    def progress() -> tuple:
        job = account.client.get(response.headers["Location"]).json()
        return job["status"], job["attempt"], job["max_attempts"]

    assert progress() == ("queued", 1, 3)
    job = claim_job(account.admin)
    assert progress() == ("running", 1, 3)
    fail_job(account.admin, job, "ingest_failed")
    assert progress() == ("queued", 2, 3)


def test_another_users_job_is_not_found(account, monkeypatch):
    path = account.connect().headers["Location"]
    monkeypatch.setitem(
        app.dependency_overrides, signed_in_user, lambda: AuthenticatedUser(user_id="someone")
    )

    for job_path in (path, f"/api/ingest-jobs/{uuid4()}", "/api/ingest-jobs/not-a-uuid"):
        response = account.client.get(job_path)
        assert (response.status_code, response.json()["code"]) == (404, "not_found")


def test_only_a_schema_that_is_too_long_gets_searched(real_worker, account, monkeypatch):
    schema = f"{account.name}_a"
    account.admin.execute(f"CREATE TABLE {schema}.other (id int)")
    account.admin.execute(f"GRANT SELECT ON {schema}.other TO {account.name}")
    response = account.connect()
    account.finish_job(response)
    monkeypatch.setattr("app.retrieval.embed_query", lambda question: [0.1] * 384)
    [(length,)] = account.admin.execute(
        "SELECT sum(length(ddl)) FROM public.tenant_schema_embeddings"
        " WHERE user_id = %s AND schema_name = %s",
        (account.name, schema),
    ).fetchall()

    def tables(max_chars, user=account.name):
        settings = Settings(_env_file=None, database_url=ADMIN_URL, full_schema_max_chars=max_chars)
        provider = TenantPgVectorRetrievalProvider(
            settings, connection_id=response.json()["id"], user_id=user
        )
        return [block.table_name for block in provider.retrieve("?", schema, top_k=1)]

    assert tables(length) == ["item", "other"]
    assert len(tables(length - 1)) == 1
    assert tables(length, user="someone") == []


# --- Refused requests -------------------------------------------------------------------------


def test_a_failed_read_saves_nothing(account):
    account.admin.execute(f"GRANT INSERT ON {account.name}_a.item TO {account.name}")

    response = account.connect()

    assert (response.status_code, response.json()["code"]) == (403, "db_credentials_rejected")
    assert account.connections() == []


def test_only_one_of_two_simultaneous_reingests_is_accepted(real_worker, account):
    response = account.connect()
    account.finish_job(response)
    connection_id = response.json()["id"]
    # Keep the first job from finishing before the second request arrives.
    with psycopg.connect(ADMIN_URL) as blocker, ThreadPoolExecutor(2) as pool:
        blocker.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('tenant_connections:' || %s, 0))",
            (account.name,),
        )
        account.client.app.state.ingest_worker.stop()
        requests = [pool.submit(account.reingest, connection_id) for _ in range(2)]
        time.sleep(0.5)
        blocker.rollback()
        responses = [request.result(timeout=10) for request in requests]

    outcomes = sorted((r.status_code, r.json().get("code")) for r in responses if r.is_error)
    assert outcomes == [(409, "ingest_in_progress")]
    assert sorted(r.status_code for r in responses) == [202, 409]


# --- Connections that failed or expired -------------------------------------------------------


def test_failed_connections_do_not_use_up_the_limit(account):
    failed = account.connect("Fails").json()
    account.fail_job()
    [connection] = account.connections()
    assert (connection["ingest_status"], connection["job_id"]) == ("failed", None)

    assert [account.connect().status_code for _ in range(4)] == [202, 202, 202, 409]
    refused = account.reingest(failed["id"])
    assert (refused.status_code, refused.json()["code"]) == (409, "connection_limit")

    account.client.delete(f"/api/connections/{account.connections()[0]['id']}")
    assert account.reingest(failed["id"]).status_code == 202


def test_an_expired_connection_can_be_reingested(real_worker, account):
    response = account.connect()
    account.finish_job(response)
    connection_id = response.json()["id"]
    account.set_connection(connection_id, "expires_at = now() - interval '1 hour'")

    again = account.reingest(connection_id)

    assert again.status_code == 202
    assert account.finish_job(again)["status"] == "succeeded"
    [connection] = account.connections()
    assert (connection["id"], connection["is_expired"]) == (connection_id, False)


def test_cleanup_leaves_running_connections_alone(account):
    expired, abandoned, gone = (account.connect(label).json()["id"] for label in "abc")
    # Re-ingested long after it was created, and past its expiry.
    account.set_connection(expired, "created_at = now() - interval '9 h', expires_at = now()")
    # Left behind by a server from before the queue.
    account.set_connection(abandoned, "created_at = now() - interval '9 h'")
    account.admin.execute("DELETE FROM public.ingest_jobs WHERE connection_id = %s", (abandoned,))
    account.set_connection(gone, "ingest_status = 'ready', expires_at = now()")
    time.sleep(0.01)

    statuses = {c["id"]: c["ingest_status"] for c in account.connections()}

    assert statuses == {expired: "running", abandoned: "failed"}


# --- Reading definitions ----------------------------------------------------------------------


def test_definitions_are_capped_by_count_and_by_bytes():
    settings = Settings(_env_file=None, max_tables_per_connection=2)
    # Each name is 60 bytes but only 22 characters, so counting characters would keep too much.
    columns = ", ".join(f'"{"語" * 19}{number:03}" int' for number in range(600))
    with psycopg.connect(ADMIN_URL) as connection:
        try:
            connection.execute("CREATE SCHEMA cap_test")
            connection.execute(f"CREATE TABLE cap_test.wide ({columns})")
            connection.execute("CREATE TABLE cap_test.second (id int)")

            definitions = read_table_definitions(connection, ["cap_test"], settings)
            assert [definition.table_name for definition in definitions] == ["second", "wide"]
            size = len(definitions[1].ddl.encode("utf-8"))
            assert MAX_DDL_SIZE_BYTES - 4 < size <= MAX_DDL_SIZE_BYTES

            connection.execute("CREATE TABLE cap_test.third (id int)")
            with pytest.raises(TooManyTablesError, match="more than 2 tables"):
                read_table_definitions(connection, ["cap_test"], settings)
        finally:
            connection.rollback()
