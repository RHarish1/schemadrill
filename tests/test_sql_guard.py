import pytest

from app.config import Settings
from app.models import DDLBlock
from app.pipeline import run_pipeline
from app.sql_guard import (
    AUTHORIZATION_DENIED_MESSAGE,
    SECURITY_REJECTED_MESSAGE,
    default_guard_config,
    guard_sql,
)

ALLOWED = {"public.customers", "public.orders"}


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO public.customers VALUES (1, 'A')",
        "UPDATE public.customers SET name = 'A'",
        "DELETE FROM public.customers",
        "DROP TABLE public.customers",
        "ALTER TABLE public.customers ADD COLUMN x integer",
        "SELECT * FROM public.customers; DROP TABLE public.customers",
        "WITH d AS (DELETE FROM public.customers RETURNING *) SELECT * FROM d",
        "WITH u AS (UPDATE public.customers SET name = 'A' RETURNING *) SELECT * FROM u",
        "WITH i AS (INSERT INTO public.customers VALUES (1, 'A') RETURNING *) SELECT * FROM i",
        "SELECT * INTO public.orders FROM public.customers",
        "SELECT * FROM public.customers FOR UPDATE",
        "MERGE INTO public.customers USING public.orders ON true WHEN MATCHED THEN DELETE",
        "TRUNCATE TABLE public.customers",
        "COPY public.customers TO '/tmp/out.csv'",
        "CALL some_proc()",
        "SET ROLE postgres",
    ],
)
def test_non_select_statements_are_rejected(sql):
    result = guard_sql(sql, ALLOWED)

    assert not result.allowed
    assert result.user_facing_message == SECURITY_REJECTED_MESSAGE


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM public.secret_data",
        "SELECT c.name FROM public.customers c JOIN public.secret_data s ON s.customer_id = c.id",
        "SELECT * FROM public.customers WHERE id IN (SELECT customer_id FROM public.secret_data)",
        "SELECT * FROM public.customers c WHERE EXISTS ("
        "SELECT 1 FROM public.secret_data s WHERE s.customer_id = c.id)",
        "WITH leaked AS (SELECT * FROM public.secret_data) SELECT * FROM public.customers",
        "WITH outer_cte AS (WITH inner_cte AS ("
        "SELECT * FROM public.secret_data) SELECT * FROM inner_cte) "
        "SELECT * FROM outer_cte",
    ],
)
def test_unauthorized_tables_are_rejected_at_any_ast_depth(sql):
    result = guard_sql(sql, ALLOWED)

    assert not result.allowed
    assert "public.secret_data" in result.referenced_tables
    assert result.user_facing_message == AUTHORIZATION_DENIED_MESSAGE
    assert "public.secret_data" not in result.user_facing_message


@pytest.mark.parametrize(
    "sql, function_name",
    [
        ("SELECT pg_read_file('/etc/passwd')", "pg_read_file"),
        ("SELECT pg_read_binary_file('/etc/passwd')", "pg_read_binary_file"),
        ("SELECT pg_ls_dir('/tmp')", "pg_ls_dir"),
        ("SELECT lo_import('/tmp/file')", "lo_import"),
        ("SELECT lo_export(1, '/tmp/file')", "lo_export"),
        ("SELECT dblink_exec('host=internal-db', 'SELECT 1')", "dblink_exec"),
        (
            "SELECT * FROM dblink('host=internal-db dbname=secret', 'SELECT 1') AS t(id integer)",
            "dblink",
        ),
        ("SELECT set_config('transaction_read_only', 'off', true)", "set_config"),
    ],
)
def test_blocked_postgres_capabilities_are_rejected(sql, function_name):
    result = guard_sql(sql, ALLOWED)

    assert not result.allowed
    assert result.blocked_functions == [function_name]
    assert result.user_facing_message == SECURITY_REJECTED_MESSAGE


def test_legitimate_queries_and_cte_are_allowed():
    simple = guard_sql("SELECT name FROM public.customers", ALLOWED)
    join = guard_sql(
        "SELECT c.name, COUNT(o.id) FROM public.customers c "
        "JOIN public.orders o ON o.customer_id = c.id GROUP BY c.name",
        ALLOWED,
    )
    cte = guard_sql("WITH recent AS (SELECT * FROM public.orders) SELECT * FROM recent", ALLOWED)
    intersect = guard_sql(
        "SELECT id FROM public.customers INTERSECT SELECT customer_id FROM public.orders",
        ALLOWED,
    )

    assert simple.allowed and simple.limit_injected
    assert join.allowed
    assert cte.allowed
    assert cte.referenced_tables == ["public.orders"]
    assert intersect.allowed


def test_blocked_function_string_literal_is_not_a_function_call():
    result = guard_sql("SELECT 'pg_read_file'", set())

    assert result.allowed
    assert result.blocked_functions == []


def test_limit_policy_is_ast_based_and_explicit():
    injected = guard_sql("SELECT * FROM public.customers", ALLOWED, default_guard_config(100))
    preserved = guard_sql(
        "SELECT * FROM public.customers LIMIT 20", ALLOWED, default_guard_config(100)
    )
    excessive = guard_sql(
        "SELECT * FROM public.customers LIMIT 101", ALLOWED, default_guard_config(100)
    )
    fetch = guard_sql(
        "SELECT * FROM public.customers FETCH FIRST 20 ROWS ONLY",
        ALLOWED,
        default_guard_config(100),
    )

    assert injected.allowed and injected.sql.endswith("LIMIT 100")
    assert injected.limit_injected
    assert preserved.allowed and not preserved.limit_injected and "LIMIT 20" in preserved.sql
    assert not excessive.allowed
    assert "maximum of 100" in excessive.rejection_reason
    assert fetch.allowed and not fetch.limit_injected


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT * FROM public.orders JOIN 5551234", "SQL parse error at line 1, column 40"),
        ("SELECT id FROM public.orders WHERE name = 'Jane Doe", "SQL parse error"),
    ],
    ids=["unexpected-value", "unclosed-quote"],
)
def test_only_the_model_sees_the_parsers_message(sql, reason):
    result = guard_sql(sql, ALLOWED)

    assert (result.allowed, result.statement_type) == (False, "UNKNOWN")
    assert result.rejection_reason == reason
    assert "5551234" in result.model_detail or "Jane Do" in result.model_detail


def test_guard_is_deterministic():
    sql = "WITH recent AS (SELECT * FROM public.orders) SELECT * FROM recent"
    results = [guard_sql(sql, ALLOWED, default_guard_config(50)).model_dump() for _ in range(10)]

    assert all(result == results[0] for result in results)


def test_pipeline_hides_unauthorized_table_details(monkeypatch):
    settings = Settings(max_retries=1, max_result_rows=100)
    monkeypatch.setattr(
        "app.pipeline.readonly_connection",
        lambda: pytest.fail("guard must reject before DB"),
    )

    result = run_pipeline(
        "question",
        "chinook",
        settings=settings,
        retrieve=lambda question, db, top_k: [
            DDLBlock(
                schema_name="public",
                table_name="customers",
                ddl_text="CREATE TABLE public.customers;",
            )
        ],
        generate_sql=lambda messages, **_: {"sql": "SELECT * FROM public.salary"},
    )

    assert result.status == "failed"
    assert result.reason == AUTHORIZATION_DENIED_MESSAGE
    assert "salary" not in result.reason


@pytest.mark.parametrize(
    "sql",
    [
        # A non-recursive CTE reading its own name reads the real table.
        "WITH users AS (SELECT * FROM users) SELECT * FROM users",
        # A nested CTE must not hide the same name outside its scope.
        "SELECT * FROM schema_embeddings, (WITH schema_embeddings AS (SELECT 1) SELECT 1) AS x",
        # A later CTE is not visible to an earlier one.
        "WITH a AS (SELECT * FROM users), users AS (SELECT 1) SELECT * FROM a",
        # PostgreSQL treats the quoted CTE "Users" and the table users as different names.
        'WITH "Users" AS (SELECT 1) SELECT * FROM users',
        # A CTE in one UNION branch does not cover the other.
        "(WITH users AS (SELECT 1) SELECT * FROM users) UNION SELECT user_id FROM users",
    ],
)
def test_cte_names_do_not_hide_real_tables(sql):
    result = guard_sql(sql, {"artist", "chinook.artist"})

    assert not result.allowed
    assert result.rejection_reason.startswith("Unauthorized table: ")


@pytest.mark.parametrize(
    "sql",
    [
        "WITH a AS (SELECT name FROM chinook.artist) SELECT * FROM a",
        "WITH a AS (SELECT name FROM chinook.artist), b AS (SELECT * FROM a) SELECT * FROM b",
        "WITH a AS (SELECT name FROM chinook.artist) SELECT * FROM (SELECT * FROM a) AS s",
        "WITH a AS (SELECT name FROM chinook.artist) SELECT 1 FROM chinook.artist "
        "WHERE name IN (SELECT name FROM a)",
        "WITH a AS (SELECT name FROM chinook.artist) SELECT * FROM a UNION SELECT * FROM a",
        "WITH A AS (SELECT name FROM chinook.artist) SELECT * FROM a",
        "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 3) "
        "SELECT * FROM n",
    ],
)
def test_legitimate_cte_references_are_allowed(sql):
    result = guard_sql(sql, {"artist", "chinook.artist"})

    assert result.allowed, result.rejection_reason


def test_change_target_is_checked_even_when_a_cte_shares_its_name():
    config = default_guard_config(mode="user_db", allow_change_scripts=True)

    result = guard_sql("WITH secret AS (SELECT 1) DELETE FROM secret", {"artist"}, config)

    assert not result.allowed
    assert result.rejection_reason == "Unauthorized table: secret"


@pytest.mark.parametrize(
    "call",
    [
        "query_to_xml('select * from public.users', true, true, '')",
        "pg_catalog.\"query_to_xml\"('select 1', true, true, '')",
        "query_to_xml_and_xmlschema('select 1', true, true, '')",
        "table_to_xml('public.users', true, true, '')",
        "schema_to_xml('public', true, true, '')",
        "database_to_xml(true, true, '')",
        "cursor_to_xml('c', 1, true, true, '')",
        "ts_stat('select to_tsvector(email) from public.users')",
        "ts_rewrite(to_tsquery('a'), 'select t, s from aliases')",
    ],
)
def test_functions_that_run_sql_from_text_are_blocked(call):
    result = guard_sql(f"SELECT {call}, name FROM chinook.artist", {"chinook.artist"})

    assert not result.allowed
    assert result.rejection_reason == "Blocked PostgreSQL function"
