"""Ingesting a user's database, with real PostgreSQL on both sides.

Set TEST_DATABASE_ADMIN_URL to a disposable database to run these. Everything they create is
deleted or rolled back.
"""

import os
import socket
import time
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
import pytest

from app.config import Settings
from app.connections import ParsedConnectionInfo, create_and_ingest_connection
from app.connections.ingest import MAX_DDL_SIZE_BYTES, read_table_definitions
from app.tenant import provision_user

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")


def test_slow_embedding_does_not_lose_the_users_connection(monkeypatch):
    """The user's database closes a connection that sits idle inside a transaction."""
    settings = Settings(
        _env_file=None,
        database_url=ADMIN_URL,
        allow_private_db_hosts_for_tests=True,
        user_db_statement_timeout_ms=300,  # Also the idle-in-transaction timeout.
    )

    def slow_embedding(text):
        time.sleep(0.5)
        return [0.1] * 384

    monkeypatch.setattr("app.connections.ingest.embed_passage", slow_embedding)
    name = f"ingest_test_{uuid4().hex[:8]}"
    url = urlparse(ADMIN_URL)
    info = ParsedConnectionInfo(
        host=url.hostname,
        port=url.port or 5432,
        database=url.path.lstrip("/"),
        user=name,
        password="pw",
        resolved_ip=socket.gethostbyname(url.hostname),
        is_pooler=False,
    )
    provision_user(name, settings)
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        try:
            admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'pw'")
            for schema in (f"{name}_a", f"{name}_b"):
                admin.execute(f"CREATE SCHEMA {schema}")
                admin.execute(f"CREATE TABLE {schema}.item (id int)")
                admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {name}")
                admin.execute(f"GRANT SELECT ON {schema}.item TO {name}")

            created = create_and_ingest_connection(
                name, "Slow", [f"{name}_a", f"{name}_b"], info, settings
            )

            saved = admin.execute(
                "SELECT count(*) FROM public.tenant_schema_embeddings WHERE connection_id = %s",
                (created.id,),
            ).fetchone()[0]
            assert (created.ingest_status, created.table_count, saved) == ("ready", 2, 2)
        finally:
            for schema in (f"{name}_a", f"{name}_b"):
                admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            admin.execute(f"DROP ROLE IF EXISTS {name}")
            admin.execute("DELETE FROM public.users WHERE user_id = %s", (name,))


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
            with pytest.raises(ValueError, match="maximum table limit"):
                read_table_definitions(connection, ["cap_test"], settings)
        finally:
            connection.rollback()
