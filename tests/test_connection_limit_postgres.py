"""Creating connections against real PostgreSQL: the limit per user, and repeated requests.

Fake cursors can't show two transactions running at the same moment. Set
TEST_DATABASE_ADMIN_URL to a disposable database to run this. The rows it creates are deleted.
"""

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from unittest.mock import Mock
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.deps import app_settings, signed_in_user
from app.config import Settings
from app.connections import ParsedConnectionInfo, service
from app.main import app
from app.models import AuthenticatedUser
from app.tenant import provision_user

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

REQUESTS = 20


@pytest.fixture
def user_id(monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url=ADMIN_URL,
        preload_embedding_model=False,
        max_connections_per_user=3,
        # The per-minute limits would otherwise refuse some requests for a different reason.
        connection_mutation_limit=1000,
        rate_limit_requests=1000,
    )
    user_id = f"limit-test-{uuid4()}"
    provision_user(user_id, settings)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    # The user's own database plays no part in the limit.
    monkeypatch.setattr("app.api.connections.parse_and_validate_db_url", _connection_info)
    monkeypatch.setattr("app.connections.service.connect_user_db", lambda *a, **k: nullcontext())
    monkeypatch.setattr("app.connections.service.verify_readonly_role", lambda *a, **k: None)
    monkeypatch.setattr("app.connections.service.read_table_definitions", Mock(return_value=[]))
    monkeypatch.setitem(app.dependency_overrides, app_settings, lambda: settings)
    monkeypatch.setitem(
        app.dependency_overrides, signed_in_user, lambda: AuthenticatedUser(user_id=user_id)
    )
    yield user_id
    with psycopg.connect(ADMIN_URL) as connection:
        connection.execute("DELETE FROM public.users WHERE user_id = %s", (user_id,))


def _connection_info(db_url, **kwargs):
    url = urlparse(db_url.get_secret_value())
    return ParsedConnectionInfo(
        host=url.hostname,
        port=5432,
        database=url.path[1:],
        user=url.username,
        password=url.password,
        resolved_ip="203.0.113.1",
        is_pooler=False,
    )


def test_simultaneous_requests_cannot_exceed_the_connection_limit(user_id):
    def create(number: int) -> tuple[int, str]:
        response = client.post(
            "/api/connections",
            headers={"X-DB-Url": "postgresql://reader:pw@h.neon.tech/db"},
            json={"label": f"Connection {number}", "schemas": ["public"]},
        )
        return response.status_code, response.json().get("code", "created")

    with TestClient(app) as client, ThreadPoolExecutor(REQUESTS) as pool:
        outcomes = Counter(pool.map(create, range(REQUESTS)))

    with psycopg.connect(ADMIN_URL) as connection:
        saved = [
            connection.execute(
                f"SELECT count(*) FROM public.{table} WHERE user_id = %s", (user_id,)
            ).fetchone()[0]
            for table in ("tenant_connections", "ingest_jobs")
        ]
    assert outcomes == {(202, "created"): 3, (409, "connection_limit"): 17}
    assert saved == [3, 3]


def test_one_users_lock_does_not_hold_up_another_user(user_id):
    with psycopg.connect(ADMIN_URL) as other_user, TestClient(app) as client:
        other_user.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('tenant_connections:someone-else', 0))"
        )
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(
                client.post,
                "/api/connections",
                headers={"X-DB-Url": "postgresql://reader:pw@h.neon.tech/db"},
                json={"label": "Mine", "schemas": ["public"]},
            )
            try:
                assert request.result(timeout=10).status_code == 202
            finally:
                other_user.rollback()


DB_URL = "postgresql://reader:s3cret-Passw0rd@h.neon.tech/db"


def _connect(client, key="key-1", *, label="Mine", schemas=("a", "b"), db_url=DB_URL):
    headers = {"X-DB-Url": db_url, **({"Idempotency-Key": key} if key else {})}
    body = {"label": label, "schemas": list(schemas)}
    return client.post("/api/connections", headers=headers, json=body)


def _saved(user_id) -> list[tuple]:
    with psycopg.connect(ADMIN_URL) as connection:
        return connection.execute(
            """
            SELECT connection.id::text, job.id::text
            FROM public.tenant_connections AS connection
            LEFT JOIN public.ingest_jobs AS job ON job.connection_id = connection.id
            WHERE connection.user_id = %s
            """,
            (user_id,),
        ).fetchall()


def test_simultaneous_requests_with_one_key_make_one_connection(user_id):
    with TestClient(app) as client, ThreadPoolExecutor(REQUESTS) as pool:
        responses = list(pool.map(lambda _: _connect(client), range(REQUESTS)))

    assert {response.status_code for response in responses} == {202}
    answers = {(response.json()["id"], response.json()["job_id"]) for response in responses}
    assert list(answers) == _saved(user_id)


def test_repeating_a_request_returns_the_same_job_and_wakes_the_worker(user_id):
    with TestClient(app) as client:
        first = _connect(client)
        app.state.ingest_worker = Mock()
        repeated = _connect(client, schemas=["b", "a"])
        app.state.ingest_worker.wake.assert_called_once()

    assert (repeated.status_code, repeated.json()) == (202, first.json())
    assert repeated.headers["Location"] == first.headers["Location"]
    # The second request didn't contact the user's database.
    assert service.read_table_definitions.call_count == 1


def test_repeating_the_request_that_took_the_last_place_is_not_refused(user_id):
    with TestClient(app) as client:
        ids = [_connect(client, f"key-{number}").json()["id"] for number in range(3)]
        repeated = _connect(client, "key-2")
        another = _connect(client, "key-3")

    assert (repeated.status_code, repeated.json()["id"]) == (202, ids[2])
    assert (another.status_code, another.json()["code"]) == (409, "connection_limit")


@pytest.mark.parametrize("status", ["ready", "failed"])
def test_repeating_a_request_after_ingestion_ended(user_id, status):
    with TestClient(app) as client:
        first = _connect(client)
        with psycopg.connect(ADMIN_URL) as connection:
            connection.execute(
                "UPDATE public.tenant_connections SET ingest_status = %s WHERE user_id = %s",
                (status, user_id),
            )
            connection.execute(
                "UPDATE public.ingest_jobs SET status = 'succeeded' WHERE user_id = %s", (user_id,)
            )
        repeated = _connect(client)

    assert repeated.status_code == 200
    assert "Location" not in repeated.headers
    assert repeated.json()["id"] == first.json()["id"]
    assert (repeated.json()["ingest_status"], repeated.json()["job_id"]) == (status, None)


@pytest.mark.parametrize(
    "change",
    [
        {"label": "Other"},
        {"schemas": ["a"]},
        {"db_url": DB_URL.replace("h.neon", "other.neon")},
        {"db_url": DB_URL.replace("/db", "/other")},
        {"db_url": DB_URL.replace("reader", "other")},
    ],
    ids=["label", "schemas", "host", "database", "role"],
)
def test_a_key_cannot_be_reused_for_a_different_connection(user_id, change):
    with TestClient(app) as client:
        assert _connect(client).status_code == 202
        response = _connect(client, **change)

    assert (response.status_code, response.json()["code"]) == (422, "idempotency_key_reused")
    assert len(_saved(user_id)) == 1


def test_users_can_use_the_same_key(user_id, monkeypatch):
    other = f"limit-test-{uuid4()}"
    settings = app.dependency_overrides[app_settings]()
    provision_user(other, settings)
    try:
        with TestClient(app) as client:
            mine = _connect(client)
            monkeypatch.setitem(
                app.dependency_overrides, signed_in_user, lambda: AuthenticatedUser(user_id=other)
            )
            # Different details, so a key shared between users would also be refused.
            theirs = _connect(client, label="Theirs")
        assert theirs.status_code == 202
        assert [row[0] for row in _saved(user_id)] == [mine.json()["id"]]
        assert [row[0] for row in _saved(other)] == [theirs.json()["id"]]
    finally:
        with psycopg.connect(ADMIN_URL) as connection:
            connection.execute("DELETE FROM public.users WHERE user_id = %s", (other,))


def test_without_a_key_every_request_makes_a_connection(user_id):
    with TestClient(app) as client:
        assert _connect(client, None).json()["id"] != _connect(client, None).json()["id"]


def test_a_key_is_free_again_after_disconnecting(user_id):
    with TestClient(app) as client:
        first = _connect(client).json()["id"]
        assert client.delete(f"/api/connections/{first}").status_code == 200
        second = _connect(client)

    assert second.status_code == 202
    assert second.json()["id"] != first


def test_the_password_is_not_saved_with_the_connection(user_id):
    with TestClient(app) as client:
        assert _connect(client).status_code == 202

    with psycopg.connect(ADMIN_URL) as connection:
        row = connection.execute(
            "SELECT to_jsonb(c)::text FROM public.tenant_connections AS c WHERE user_id = %s",
            (user_id,),
        ).fetchone()[0]
    assert "key-1" in row
    assert "s3cret" not in row
