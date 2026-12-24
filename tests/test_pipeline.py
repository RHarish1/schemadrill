from contextlib import contextmanager

import pytest
from psycopg import Error as PsycopgError
from psycopg.errors import DivisionByZero

from app.models import DDLBlock, RowCapExceeded, SqlResponse
from app.pipeline import run_pipeline


class FakeDataFrame:
    def to_markdown(self, index=False):
        return "| value |\n|---|\n| 1 |"


@pytest.fixture(autouse=True)
def stub_dry_run(monkeypatch):
    monkeypatch.setattr("app.pipeline.dry_run", lambda connection, sql: None)


def _settings(max_retries=3, disable_self_correction=False):
    from app.config import Settings

    return Settings(
        max_retries=max_retries,
        disable_self_correction=disable_self_correction,
        top_k=3,
    )


def _retrieve(question, db, top_k):
    return [DDLBlock(schema_name=db, table_name="artist", ddl_text="CREATE TABLE artist;")]


def test_parse_error_retries_then_executes(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT FROM"), SqlResponse(sql="SELECT 1")])
    prompts = []
    executed = []

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr(
        "app.pipeline.execute",
        lambda connection, sql, max_rows: executed.append(sql) or FakeDataFrame(),
    )

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: prompts.append(messages) or next(generated),
    )

    assert result.status == "success"
    assert result.attempts == 2
    retry_prompt = prompts[1][1]["content"]
    assert "could not be parsed as PostgreSQL" in retry_prompt
    assert "Parser detail: SQL parse error:" in retry_prompt
    assert executed == ["SELECT 1 LIMIT 1000"]


def test_dry_run_error_retries_with_specific_feedback(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT missing"), SqlResponse(sql="SELECT 1")])
    prompts = []

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr("app.pipeline.dry_run", _dry_run_fails_once)
    monkeypatch.setattr("app.pipeline.execute", lambda connection, sql, max_rows: FakeDataFrame())

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: prompts.append(messages) or next(generated),
    )

    assert result.status == "success"
    assert result.attempts == 2
    assert "failed PostgreSQL EXPLAIN validation" in prompts[1][1]["content"]


def test_guard_rejection_reason_reaches_model_but_not_user():
    prompts = []

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: prompts.append(messages)
        or SqlResponse(sql=f"SELECT * FROM secret_{len(prompts)}"),
    )

    assert result.status == "failed"
    assert result.reason == "You do not have access to the requested data."
    assert "Rejection reason: Unauthorized table: secret_1" in prompts[1][1]["content"]
    # Stateless retry: attempt 3 carries only attempt 2's SQL and error.
    assert len(prompts[2]) == 2
    assert "secret_2" in prompts[2][1]["content"]
    assert "secret_1" not in prompts[2][1]["content"]


def test_retry_budget_returns_failure(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT FROM")] * 3)
    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(max_retries=3),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: next(generated),
    )

    assert result.status == "failed"
    assert result.attempts == 3


def test_disable_self_correction_stops_after_first_failure(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT FROM"), SqlResponse(sql="SELECT 1")])
    generate_calls = []

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(max_retries=3, disable_self_correction=True),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: generate_calls.append(messages) or next(generated),
    )

    assert result.status == "failed"
    assert result.attempts == 1
    assert len(generate_calls) == 1


def test_self_correction_enabled_preserves_second_generation(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT FROM"), SqlResponse(sql="SELECT 1")])
    generate_calls = []

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr("app.pipeline.execute", lambda connection, sql, max_rows: FakeDataFrame())

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(max_retries=3, disable_self_correction=False),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: generate_calls.append(messages) or next(generated),
    )

    assert result.status == "success"
    assert result.attempts == 2
    assert len(generate_calls) == 2


def test_row_cap_gets_one_regeneration_and_checks_before_execute(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT 1"), SqlResponse(sql="SELECT 1 LIMIT 1")])
    executions = []
    checks = []
    outcomes = iter(["row_cap", FakeDataFrame()])

    def execute_with_row_cap(connection, sql, max_rows):
        executions.append(sql)
        outcome = next(outcomes)
        if outcome == "row_cap":
            raise RowCapExceeded("too many")
        return outcome

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr("app.pipeline.execute", execute_with_row_cap)

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: next(generated),
        pre_execute_check=checks.append,
    )

    assert result.status == "success"
    assert result.attempts == 2
    assert checks == ["SELECT 1 LIMIT 1000", "SELECT 1 LIMIT 1"]
    assert executions == ["SELECT 1 LIMIT 1000", "SELECT 1 LIMIT 1"]


def test_a_value_that_breaks_the_query_gets_another_try(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT 1"), SqlResponse(sql="SELECT 2")])
    outcomes = iter([DivisionByZero("division by zero"), FakeDataFrame()])
    prompts = []

    def execute(connection, sql, max_rows):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr("app.pipeline.execute", execute)

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: prompts.append(messages) or next(generated),
    )

    assert (result.status, result.attempts) == ("success", 2)
    assert result.execution_trace.retry_reasons == ["Query execution"]
    assert "failed while running" in prompts[1][1]["content"]
    assert "Database detail: division by zero" in prompts[1][1]["content"]


def test_real_execution_error_does_not_regenerate(monkeypatch):
    generated = iter([SqlResponse(sql="SELECT 1")])
    generate_calls = []

    monkeypatch.setattr("app.pipeline.readonly_connection", lambda: _connection())
    monkeypatch.setattr("app.pipeline.execute", _execute_fails)

    result = run_pipeline(
        "question",
        "chinook",
        settings=_settings(),
        retrieve=_retrieve,
        generate_sql=lambda messages, **_: generate_calls.append(messages) or next(generated),
    )

    assert result.status == "failed"
    assert result.attempts == 1
    assert len(generate_calls) == 1


@contextmanager
def _connection():
    yield object()


def _dry_run_fails_once(connection, sql):
    if sql.startswith("SELECT missing"):
        raise PsycopgError("missing column")


def _execute_fails(connection, sql, max_rows):
    raise PsycopgError("connection failed")
