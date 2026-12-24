"""Enum values and CHECK rules in table definitions, from real PostgreSQL.

The model may only see what a definition says, never what the rows contain. Set
TEST_DATABASE_ADMIN_URL to a disposable database to run these. Everything is rolled back.
"""

import os

import psycopg
import pytest

from app.schema import MAX_RULE_LENGTH, table_ddls

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

_FIXTURE = f"""
CREATE SCHEMA rule_test;
CREATE TYPE rule_test.ship_status AS ENUM ('pending', 'it''s here', 'cancelled');
CREATE TYPE rule_test.long_list AS ENUM ({", ".join(f"'value {n}'" for n in range(200))});
CREATE TABLE rule_test.shipment (
  shipment_id int PRIMARY KEY,
  status rule_test.ship_status NOT NULL,
  history rule_test.ship_status[],
  kind text CHECK (kind IN ('air', 'sea')),
  weight numeric CHECK (weight > 0),
  secret text CHECK (secret <> 'classified'),
  region rule_test.long_list,
  carrier text,
  tags text[],
  CHECK (carrier <> '{"x" * MAX_RULE_LENGTH}')
);
CREATE TABLE rule_test.plain (note text);
INSERT INTO rule_test.shipment (shipment_id, status, kind, carrier)
  VALUES (1, 'pending', 'air', 'ROW-VALUE');
INSERT INTO rule_test.plain VALUES ('pending'), ('ROW-VALUE');
CREATE ROLE rule_test_reader NOLOGIN;
GRANT USAGE ON SCHEMA rule_test TO rule_test_reader;
GRANT SELECT ON rule_test.plain TO rule_test_reader;
GRANT SELECT (shipment_id, status, history, kind, weight, region, carrier, tags)
  ON rule_test.shipment TO rule_test_reader;
"""


@pytest.fixture(scope="module")
def ddls():
    with psycopg.connect(ADMIN_URL) as connection:
        try:
            connection.execute(_FIXTURE)
            connection.execute("SET LOCAL ROLE rule_test_reader")
            yield table_ddls(connection, "rule_test", ["shipment", "plain"])
        finally:
            connection.rollback()


def test_allowed_values_are_part_of_the_definition(ddls):
    assert ddls["shipment"] == (
        "CREATE TABLE rule_test.shipment (\n"
        "  shipment_id integer NOT NULL,\n"
        "  status rule_test.ship_status NOT NULL,\n"
        "  history rule_test.ship_status[],\n"
        "  kind text,\n"
        "  weight numeric,\n"
        "  region rule_test.long_list,\n"
        "  carrier text,\n"
        "  tags text[],\n"
        "  CHECK (kind = ANY (ARRAY['air'::text, 'sea'::text])),\n"
        "  CHECK (weight > 0::numeric)\n"
        ");\n"
        "CREATE TYPE rule_test.ship_status AS ENUM ('pending', 'it''s here', 'cancelled');"
    )


def test_a_column_without_a_rule_gets_no_values(ddls):
    assert ddls["plain"] == "CREATE TABLE rule_test.plain (\n  note text\n);"


def test_rows_and_hidden_columns_stay_out(ddls):
    everything = "".join(ddls.values())

    assert "ROW-VALUE" not in everything
    assert "secret" not in everything
    assert "classified" not in everything


def test_very_long_lists_and_rules_are_left_out(ddls):
    assert "value 1" not in ddls["shipment"]
    assert "xxx" not in ddls["shipment"]
