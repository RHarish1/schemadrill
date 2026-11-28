"""Foreign-key lookups against real PostgreSQL, as a role that only has SELECT.

Fake cursors can't reproduce PostgreSQL's privilege rules: information_schema hides foreign
keys from SELECT-only roles without raising an error. Set TEST_DATABASE_ADMIN_URL to a
disposable database to run these. Everything they create is rolled back.
"""

import os
from contextlib import contextmanager

import psycopg
import pytest

from app.models import DDLBlock
from app.retrieval import _retrieve_with_fk_expansion
from app.schema import table_ddl

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

_FIXTURE = """
CREATE SCHEMA fk_test;
CREATE TABLE fk_test.account (tenant_id int, account_id int, PRIMARY KEY (tenant_id, account_id));
CREATE TABLE fk_test.product (product_id int PRIMARY KEY);
CREATE TABLE fk_test.hidden (hidden_id int PRIMARY KEY);
CREATE TABLE fk_test.item (
  tenant_id int, account_id int,
  product_id int REFERENCES fk_test.product,
  hidden_id int REFERENCES fk_test.hidden,
  FOREIGN KEY (tenant_id, account_id) REFERENCES fk_test.account
);
CREATE TABLE fk_test.event (event_id int, product_id int REFERENCES fk_test.product)
  PARTITION BY RANGE (event_id);
CREATE TABLE fk_test.target (id int PRIMARY KEY) PARTITION BY RANGE (id);
CREATE TABLE fk_test.target_1 PARTITION OF fk_test.target FOR VALUES FROM (0) TO (10);
CREATE TABLE fk_test.pointer (target_id int REFERENCES fk_test.target);
CREATE ROLE fk_test_reader NOLOGIN;
GRANT USAGE ON SCHEMA fk_test TO fk_test_reader;
GRANT SELECT ON fk_test.account, fk_test.product, fk_test.item, fk_test.event,
  fk_test.target, fk_test.pointer TO fk_test_reader;
"""


@pytest.fixture
def reader():
    with psycopg.connect(ADMIN_URL) as connection:
        try:
            connection.execute(_FIXTURE)
            connection.execute("SET LOCAL ROLE fk_test_reader")
            yield connection
        finally:
            connection.rollback()


def _foreign_key_lines(ddl: str) -> list[str]:
    return sorted(line.strip().rstrip(",") for line in ddl.splitlines() if "FOREIGN KEY" in line)


def test_select_only_role_sees_foreign_keys_with_columns_paired(reader):
    ddl = table_ddl(reader, "fk_test", "item")

    # The two-column key is one line with matching column order. The key pointing at a table
    # the role can't read is left out.
    assert _foreign_key_lines(ddl) == [
        "FOREIGN KEY (product_id) REFERENCES product(product_id)",
        "FOREIGN KEY (tenant_id, account_id) REFERENCES account(tenant_id, account_id)",
    ]


def test_partitioned_tables_list_each_foreign_key_once(reader):
    assert _foreign_key_lines(table_ddl(reader, "fk_test", "event")) == [
        "FOREIGN KEY (product_id) REFERENCES product(product_id)"
    ]
    assert _foreign_key_lines(table_ddl(reader, "fk_test", "pointer")) == [
        "FOREIGN KEY (target_id) REFERENCES target(id)"
    ]


def test_select_only_role_expands_along_foreign_keys(reader, monkeypatch):
    reader.execute("RESET ROLE")
    reader.execute(
        """
        CREATE TEMP TABLE schema_embeddings ON COMMIT DROP AS
        SELECT 'fk_test'::text AS schema_name, name AS table_name,
               'CREATE TABLE fk_test.' || name AS ddl_text
        FROM unnest(ARRAY['account', 'product', 'item']) AS name;
        GRANT SELECT ON schema_embeddings TO fk_test_reader;
        """
    )
    reader.execute("SET LOCAL ROLE fk_test_reader")

    @contextmanager
    def connection():
        yield reader

    monkeypatch.setattr("app.retrieval.readonly_connection", connection)
    item = DDLBlock(schema_name="fk_test", table_name="item", ddl_text="CREATE TABLE item;")

    result = _retrieve_with_fk_expansion([item], "fk_test")

    assert result.fk_added == ["fk_test.account", "fk_test.product"]
