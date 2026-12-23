"""The limit on connections per user, against real PostgreSQL.

Fake cursors can't show two transactions counting at the same moment. Set
TEST_DATABASE_ADMIN_URL to a disposable database to run this. The rows it creates are deleted.
"""

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.deps import app_settings, signed_in_user
from app.config import Settings
from app.connections import ParsedConnectionInfo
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
    monkeypatch.setattr("app.connections.service.read_table_definitions", lambda *a, **k: [])
    monkeypatch.setitem(app.dependency_overrides, app_settings, lambda: settings)
    monkeypatch.setitem(
        app.dependency_overrides, signed_in_user, lambda: AuthenticatedUser(user_id=user_id)
    )
    yield user_id
    with psycopg.connect(ADMIN_URL) as connection:
        connection.execute("DELETE FROM public.users WHERE user_id = %s", (user_id,))


def _connection_info(*args, **kwargs):
    return ParsedConnectionInfo(
        host="h.neon.tech",
        port=5432,
        database="db",
        user="reader",
        password="pw",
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
