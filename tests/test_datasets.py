import re
import sqlite3
from types import SimpleNamespace

import pytest

from app.config import Settings
from evaluation.datasets import DATASETS, dataset_catalog, dataset_questions, get_dataset


def test_registry_contains_all_datasets_and_stable_questions():
    assert set(DATASETS) == {"chinook", "ecommerce", "organization", "complex_synthetic"}
    for dataset_id in DATASETS:
        questions = dataset_questions(dataset_id)
        assert questions
        assert len({question["question_id"] for question in questions}) == len(questions)
        assert all(question["db"] == dataset_id for question in questions)
        assert all(question["gold_sql"].strip() for question in questions)
        assert {question.get("difficulty") for question in questions} <= {
            "easy",
            "medium",
            "hard",
            None,
        }


def test_registry_rejects_unknown_dataset():
    with pytest.raises(ValueError, match="Unknown benchmark dataset"):
        get_dataset("not-a-dataset")


def test_dataset_catalog_exposes_only_curated_datasets():
    catalog = dataset_catalog()
    assert [dataset["id"] for dataset in catalog] == list(DATASETS)
    assert all(set(dataset) == {"id", "label", "description", "examples"} for dataset in catalog)
    assert all(dataset["examples"] for dataset in catalog)
    assert all(dataset["id"] != "postgres" for dataset in catalog)


def test_synthetic_questions_cover_expected_relationship_traps():
    questions = dataset_questions("complex_synthetic")
    sql = "\n".join(question["gold_sql"] for question in questions)
    assert "tenant_id" in sql
    assert "IS NULL" in sql
    assert "DISTINCT" in sql


def test_provisioning_database_url_uses_ingest_for_readonly_role():
    from app.config import Settings
    from app.tenant import _provisioning_database_url

    local_settings = Settings(
        database_url="postgresql://schemadrill_readonly:schemadrill@db:5432/schemadrill",
        ingest_database_url="postgresql://schemadrill_admin:schemadrill@db:5432/schemadrill",
    )
    assert _provisioning_database_url(local_settings) == local_settings.ingest_database_url
    assert local_settings.control_plane_database_url == local_settings.ingest_database_url

    managed_settings = Settings(
        database_url="postgresql://neondb_owner:secret@ep-demo.neon.tech/neondb",
        ingest_database_url="postgresql://schemadrill_admin:schemadrill@localhost:5432/schemadrill",
    )
    assert _provisioning_database_url(managed_settings) == managed_settings.database_url
    assert managed_settings.control_plane_database_url == managed_settings.database_url

    split_neon_settings = Settings(
        database_url="postgresql://schemadrill_readonly:secret@ep-demo-pooler.c-4.aws.neon.tech/neondb",
        ingest_database_url="postgresql://neondb_owner:secret@ep-demo.c-4.aws.neon.tech/neondb",
    )
    assert split_neon_settings.control_plane_database_url == split_neon_settings.ingest_database_url


def test_provision_user_skips_ddl_when_connected_as_readonly_role(monkeypatch):
    from app.config import Settings
    from app.tenant import _ensure_tenant_schema, provision_user

    _ensure_tenant_schema.cache_clear()
    executed_sql: list[str] = []
    executemany_calls: list[tuple[str, list[tuple[str, str, str, str]]]] = []

    class FakeCursor:
        def fetchone(self):
            return ("user-123",)

        def executemany(self, query, params):
            executemany_calls.append((query, list(params)))

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=None):
            executed_sql.append(query)
            return FakeCursor()

        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    monkeypatch.setattr("app.tenant.psycopg.connect", lambda url: FakeConnection())
    readonly_remote_settings = Settings(
        database_url="postgresql://schemadrill_readonly:secret@ep-demo.neon.tech/neondb",
        ingest_database_url="postgresql://schemadrill_admin:schemadrill@localhost:5432/schemadrill",
    )

    assert provision_user("user-123", readonly_remote_settings) is True
    assert len(executed_sql) == 1
    assert "INSERT INTO public.users" in executed_sql[0]
    assert len(executemany_calls) == 1
    assert len(executemany_calls[0][1]) == 4


def test_provision_user_captures_identity_and_backfills_existing_user(monkeypatch):
    from app.config import Settings
    from app.models import AuthenticatedUser
    from app.tenant import _ensure_tenant_schema, get_user, provision_user

    _ensure_tenant_schema.cache_clear()
    executed_calls: list[tuple[str, tuple | None]] = []
    is_new = True
    stored_row = ("user-456", "dana@example.com", "Dana Scully")

    class FakeCursor:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

        def executemany(self, query, params):
            executed_calls.append((query, tuple(params)))

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=None):
            executed_calls.append((query, params))
            if "INSERT INTO public.users" in query:
                return FakeCursor(("user-456",) if is_new else None)
            if "SELECT user_id, email, display_name" in query:
                return FakeCursor(stored_row)
            return FakeCursor(None)

        def cursor(self):
            return FakeCursor(None)

        def commit(self):
            pass

    monkeypatch.setattr("app.tenant.psycopg.connect", lambda url: FakeConnection())
    settings = Settings(
        database_url="postgresql://schemadrill_readonly:secret@ep-demo.neon.tech/neondb",
        ingest_database_url="postgresql://schemadrill_admin:schemadrill@localhost:5432/schemadrill",
    )

    assert (
        provision_user(
            "user-456",
            settings,
            email=" dana@example.com ",
            display_name=" Dana Scully ",
        )
        is True
    )
    insert_sql, insert_params = executed_calls[0]
    assert "INSERT INTO public.users (user_id, email, display_name)" in insert_sql
    assert insert_params == ("user-456", "dana@example.com", "Dana Scully")

    executed_calls.clear()
    is_new = False
    assert (
        provision_user(
            "user-456",
            settings,
            email="dana@example.com",
            display_name="Dana Scully",
        )
        is False
    )
    assert len(executed_calls) == 2
    assert "INSERT INTO public.users" in executed_calls[0][0]
    update_sql, update_params = executed_calls[1]
    assert "UPDATE public.users" in update_sql
    assert "IS NOT NULL" not in update_sql
    assert update_sql.count("%s") == update_sql.count("%s::text") == 5
    assert update_params == (
        "dana@example.com",
        "Dana Scully",
        "user-456",
        "dana@example.com",
        "Dana Scully",
    )

    executed_calls.clear()
    assert (
        provision_user(
            "user-456",
            settings,
            email="dana@example.com",
            display_name=None,
        )
        is False
    )
    assert executed_calls[1][1] == (
        "dana@example.com",
        None,
        "user-456",
        "dana@example.com",
        None,
    )

    executed_calls.clear()
    assert provision_user("user-456", settings, email=None, display_name="   ") is False
    assert len(executed_calls) == 1

    assert get_user("user-456", settings) == AuthenticatedUser(
        user_id="user-456",
        email="dana@example.com",
        display_name="Dana Scully",
    )


def test_user_tables_are_not_readable_by_the_serving_role(monkeypatch):
    from pathlib import Path

    from app.tenant import get_user, user_has_dataset

    used_urls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query, params=None):
            return SimpleNamespace(fetchone=lambda: None if "email" in query else (True,))

    def connect(url, **kwargs):
        used_urls.append(url)
        return Connection()

    monkeypatch.setattr("app.tenant.psycopg.connect", connect)
    settings = Settings(
        database_url="postgresql://schemadrill_readonly:x@db:5432/schemadrill",
        ingest_database_url="postgresql://schemadrill_admin:x@db:5432/schemadrill",
    )

    get_user("user-1", settings)
    user_has_dataset("user-1", "chinook", settings)

    assert used_urls == [settings.ingest_database_url] * 2
    tenant_sql = (Path(__file__).resolve().parent.parent / "scripts" / "tenant.sql").read_text()
    assert "REVOKE ALL ON public.users, public.user_datasets" in tenant_sql
    assert "GRANT" not in tenant_sql


def test_ecommerce_gold_queries_return_the_expected_answers():
    """Run the gold SQL on the fixture data, so a wrong reference query can't go unnoticed."""
    database = sqlite3.connect(":memory:")
    database.execute("ATTACH ':memory:' AS ecommerce")
    for statement in DATASETS["ecommerce"].schema_sql.split(";"):
        statement = statement.strip()
        table = re.match(r"CREATE TABLE IF NOT EXISTS (ecommerce\.\w+) \((.*)\)$", statement, re.S)
        if table:
            body = re.sub(r"CHECK \([^()]*\)|PRIMARY KEY \([^()]*\)", "", table[2])
            columns = [part.split()[0] for part in re.split(r",(?![^(]*\))", body) if part.strip()]
            database.execute(f"CREATE TABLE {table[1]} ({', '.join(columns)})")
        elif statement.startswith("INSERT"):
            database.execute(statement.replace("ON CONFLICT DO NOTHING", ""))

    answers = {
        question["question_id"]: database.execute(question["gold_sql"]).fetchall()
        for question in dataset_questions("ecommerce")
    }

    assert answers["ecommerce-001"] == [("Margaret",)]
    assert answers["ecommerce-002"] == [("Webcam",)]
    # Order 101 has two items and one matching payment, so it must not be listed.
    assert answers["ecommerce-005"] == [(102,), (103,), (104,)]
    assert answers["ecommerce-006"] == [(102,)]
