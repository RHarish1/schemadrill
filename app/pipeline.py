import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, Protocol
from urllib.parse import unquote, urlparse

import psycopg
import sqlglot
from psycopg import Error as PsycopgError
from pydantic import SecretStr
from sqlglot import exp

from app.config import (
    Settings,
    get_request_id,
    get_settings,
    reset_active_db_url,
    set_active_db_url,
)
from app.connections import (
    ConnectionMismatchError,
    DatabaseTimeoutError,
    ParsedConnectionInfo,
    TenantConnectionSummary,
    connect_user_db,
    parse_and_validate_db_url,
)
from app.db import readonly_connection
from app.executor import dry_run, execute
from app.instrumentation import PipelineTelemetry
from app.llm_client import ModelRoutingState, generate
from app.models import QueryResult, RetrievalResult, RetryState, RowCapExceeded, SqlResponse
from app.prompting import estimate_prompt_tokens, feedback, messages_for_retry
from app.reliability import ReliabilityMetrics, classify_provider_error, sanitize_log_detail
from app.retrieval import TenantPgVectorRetrievalProvider, get_retrieval_provider
from app.sql_guard import DEMO_CHANGE_REJECTED_MESSAGE, default_guard_config, guard_sql
from app.trace import (
    InternalTrace,
    build_public_execution_trace,
    reset_current_trace,
    set_current_trace,
)

logger = logging.getLogger(__name__)


class PipelineStage(Protocol):
    def __call__(self, state: RetryState) -> RetryState: ...


class _RetryStage(Exception):
    def __init__(self, kind: str, detail: str, *, model_detail: str | None = None) -> None:
        self.kind = kind
        # `detail` is safe to log and show to the user; `model_detail` only goes into the
        # retry prompt.
        self.detail = detail
        self.model_detail = model_detail or detail


class _TerminalStage(Exception):
    def __init__(
        self,
        reason: str,
        *,
        hint_code: str | None = None,
        hint_message: str | None = None,
        clear_sql: bool = False,
    ) -> None:
        super().__init__(reason)
        self.hint_code = hint_code
        self.hint_message = hint_message
        self.clear_sql = clear_sql


def _is_obviously_unintelligible(question: str) -> bool:
    return sum(1 for ch in question if ch.isalnum()) < 2


def _available_tables_hint(blocks: list) -> str | None:
    names: list[str] = []
    for block in blocks:
        name = getattr(block, "table_name", None)
        if name and name not in names:
            names.append(name)
    if not names:
        return None
    return f"Available tables in this schema: {', '.join(names[:6])}."


def _is_tableless_literal_reply(sql: str, referenced_tables: list[str]) -> bool:
    """Catch LLM chat-fallback queries like SELECT 'I am an AI...' with no tables."""
    if referenced_tables or not sql.strip():
        return False
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return False
    return any(
        isinstance(lit, exp.Literal) and lit.is_string for lit in parsed.find_all(exp.Literal)
    )


def _provider_error_summary(error: Exception) -> str:
    category = classify_provider_error(error).category
    if category == "invalid_key":
        return "API key was rejected by provider."
    if category == "rate_limit":
        return "AI model rate limit reached."
    if category == "unavailable":
        return "Provider temporarily unavailable."
    return "SQL generation failed."


def build_pipeline_stages(
    question: str,
    db: str,
    settings: Settings,
    retrieve: Callable[..., list] | None,
    generate_sql: Callable[..., object],
    pre_execute_check: Callable[[str], None] | None,
    result: dict[str, object],
    allowed_tables: set[str] | None = None,
    telemetry: PipelineTelemetry | None = None,
    trace: InternalTrace | None = None,
    api_key: SecretStr | None = None,
    routing: ModelRoutingState | None = None,
    user_id: str | None = None,
    connection_summary: TenantConnectionSummary | None = None,
    parsed_connection_info: ParsedConnectionInfo | None = None,
) -> list[PipelineStage]:
    if retrieve is not None:
        retrieve_fn = retrieve
    elif connection_summary is not None and user_id is not None:
        retrieve_fn = TenantPgVectorRetrievalProvider(
            settings,
            connection_id=connection_summary.id,
            user_id=user_id,
        ).retrieve
    else:
        retrieve_fn = get_retrieval_provider(settings).retrieve

    is_user_db = connection_summary is not None
    retrieval_complete = False
    authorized_tables = (
        {table.lower() for table in allowed_tables} if allowed_tables is not None else None
    )

    def retrieval_stage(state: RetryState) -> RetryState:
        nonlocal authorized_tables, retrieval_complete
        if not retrieval_complete:
            started = time.perf_counter()
            try:
                with (
                    telemetry.span("retrieval", attempt=state.attempt)
                    if telemetry
                    else _null_span()
                ):
                    retrieved = retrieve_fn(question, db, settings.top_k)
            except Exception:
                if trace is not None:
                    trace.record_stage(
                        "Schema retrieval",
                        status="failed",
                        duration_ms=(time.perf_counter() - started) * 1000,
                        details={"summary": "Schema retrieval failed."},
                    )
                raise
            elapsed_ms = (time.perf_counter() - started) * 1000
            fk_added_count = 0
            if isinstance(retrieved, RetrievalResult):
                state.retrieved_ddl = retrieved.blocks
                fk_added_count = len(retrieved.fk_added)
                if telemetry:
                    telemetry.retrieval = {
                        "tables_retrieved": len(retrieved.blocks),
                        "foreign_keys_added": fk_added_count,
                        "foreign_key_tables": retrieved.fk_added,
                        "context_characters": sum(
                            len(block.ddl_text) for block in retrieved.blocks
                        ),
                    }
            else:
                state.retrieved_ddl = retrieved
                if telemetry:
                    telemetry.retrieval = {
                        "tables_retrieved": len(retrieved),
                        "foreign_keys_added": 0,
                        "foreign_key_tables": [],
                        "context_characters": sum(len(block.ddl_text) for block in retrieved),
                    }
            if trace is not None:
                table_ids = [
                    f"{block.schema_name}.{block.table_name}" for block in state.retrieved_ddl
                ]
                table_names = [block.table_name for block in state.retrieved_ddl]
                trace.record_retrieval(table_ids, table_names, fk_added_count=fk_added_count)
                trace.record_stage(
                    "Schema retrieval",
                    status="completed",
                    duration_ms=elapsed_ms,
                    details={"tables_identified": len(trace.retrieved_tables)},
                    accumulate_duration=False,
                )
            retrieved_tables = {
                table_name
                for block in state.retrieved_ddl
                for table_name in (
                    f"{block.schema_name}.{block.table_name}".lower(),
                    block.table_name.lower(),
                )
            }
            authorized_tables = (authorized_tables or set()) | retrieved_tables
            retrieval_complete = True
        return state

    def generation_stage(state: RetryState) -> RetryState:
        prompt_started = time.perf_counter()
        messages = messages_for_retry(state, allow_change_scripts=is_user_db)
        prompt_ms = (time.perf_counter() - prompt_started) * 1000
        request_chars = sum(len(item["content"]) for item in messages)
        if trace is not None:
            trace.record_prompting(prompt_ms, estimate_prompt_tokens(messages), request_chars)

        llm_started = time.perf_counter()
        active_model = (
            routing.model_name if (routing and routing.model_name) else settings.model_name
        )
        try:
            with telemetry.span("model_call", attempt=state.attempt) if telemetry else _null_span():
                raw_response = generate_sql(messages, api_key=api_key, routing=routing)
                response = SqlResponse.model_validate(raw_response)
        except Exception as error:
            llm_ms = (time.perf_counter() - llm_started) * 1000
            used_model = routing.model_name if (routing and routing.model_name) else active_model
            if trace is not None:
                if routing is not None:
                    trace.fallback_used = routing.fallback_used
                trace.record_llm_call(
                    provider="Google Gemini",
                    model=used_model,
                    duration_ms=llm_ms,
                )
                trace.record_stage(
                    "SQL generation",
                    status="failed",
                    duration_ms=llm_ms,
                    details={
                        "provider": "Google Gemini",
                        "model": used_model,
                        "summary": _provider_error_summary(error),
                    },
                )
            raise

        llm_ms = (time.perf_counter() - llm_started) * 1000
        used_model = routing.model_name if (routing and routing.model_name) else active_model
        if trace is not None:
            if routing is not None:
                trace.fallback_used = routing.fallback_used
            trace.record_llm_call(
                provider="Google Gemini",
                model=used_model,
                duration_ms=llm_ms,
            )
            trace.record_stage(
                "SQL generation",
                status="completed",
                duration_ms=llm_ms,
                details={
                    "provider": "Google Gemini",
                    "model": used_model,
                },
            )
        if telemetry:
            telemetry.model_calls.append(
                {
                    "attempt": state.attempt,
                    "input_tokens": None,
                    "output_tokens": None,
                    "estimated_cost": None,
                    "provider_latency_ms": None,
                    "request_characters": request_chars,
                    "response_parse_ms": None,
                }
            )
        if response.intent in ("irrelevant", "needs_detail") or not response.sql.strip():
            hint_code = "irrelevant_query" if response.intent == "irrelevant" else "needs_detail"
            default_msg = (
                "Please ask a question relevant to the selected database."
                if hint_code == "irrelevant_query"
                else "Please clarify what you'd like to look up in the selected database."
            )
            message = (response.message or "").strip() or default_msg
            raise _TerminalStage(
                message,
                hint_code=hint_code,
                hint_message=_available_tables_hint(state.retrieved_ddl),
                clear_sql=True,
            )
        state.last_sql = response.sql
        return state

    @contextmanager
    def _execution_connection() -> Iterator[psycopg.Connection]:
        if is_user_db:
            assert parsed_connection_info is not None
            conn_started = time.perf_counter()
            with connect_user_db(parsed_connection_info, settings=settings) as conn:
                conn_ms = (time.perf_counter() - conn_started) * 1000
                if trace is not None:
                    trace.user_db_connect_ms = (trace.user_db_connect_ms or 0.0) + conn_ms
                yield conn
        else:
            with readonly_connection() as conn:
                yield conn

    def gate_stage(state: RetryState) -> RetryState:
        started = time.perf_counter()
        guard_cfg = default_guard_config(
            settings.max_result_rows,
            mode="user_db" if is_user_db else "demo",
            allow_change_scripts=is_user_db,
        )
        with telemetry.span("sql_validation", attempt=state.attempt) if telemetry else _null_span():
            guard_result = guard_sql(
                state.last_sql or "",
                authorized_tables or set(),
                guard_cfg,
            )
        if not guard_result.allowed:
            validation_ms = (time.perf_counter() - started) * 1000
            kind = "parse_error" if guard_result.statement_type == "UNKNOWN" else "sql_guard"
            if not is_user_db and guard_result.intent == "change":
                if trace is not None:
                    trace.record_validation(
                        attempt=state.attempt,
                        duration_ms=validation_ms,
                        allowed=False,
                        statement_type=guard_result.statement_type,
                        limit_injected=False,
                        dry_run_passed=False,
                        rejection_reason=guard_result.rejection_reason,
                    )
                    trace.record_stage(
                        "SQL validation",
                        status="failed",
                        duration_ms=validation_ms,
                        details={
                            "summary": DEMO_CHANGE_REJECTED_MESSAGE,
                            "sql_syntax": "passed",
                            "read_only_policy": "failed",
                            "dry_run": "skipped",
                        },
                    )
                raise _TerminalStage(DEMO_CHANGE_REJECTED_MESSAGE)
            summary = (
                "Generated SQL could not be parsed as valid PostgreSQL."
                if kind == "parse_error"
                else (
                    guard_result.user_facing_message
                    or "The generated query was rejected by the security policy."
                )
            )
            if trace is not None:
                trace.record_validation(
                    attempt=state.attempt,
                    duration_ms=validation_ms,
                    allowed=False,
                    statement_type=guard_result.statement_type,
                    limit_injected=False,
                    dry_run_passed=False,
                    rejection_reason=guard_result.rejection_reason,
                )
                validation_checks = (
                    {
                        "summary": summary,
                        "sql_syntax": "failed",
                        "read_only_policy": "skipped",
                        "dry_run": "skipped",
                    }
                    if kind == "parse_error"
                    else {
                        "summary": summary,
                        "sql_syntax": "passed",
                        "read_only_policy": "failed",
                        "dry_run": "skipped",
                    }
                )
                trace.record_stage(
                    "SQL validation",
                    status="failed",
                    duration_ms=validation_ms,
                    details=validation_checks,
                )
            raise _RetryStage(
                kind,
                guard_result.user_facing_message or "Security policy rejection",
                model_detail=(
                    guard_result.model_detail or guard_result.rejection_reason or ""
                ).partition("\n")[0],
            )

        if guard_result.intent == "read" and _is_tableless_literal_reply(
            guard_result.sql or "", guard_result.referenced_tables
        ):
            validation_ms = (time.perf_counter() - started) * 1000
            msg = "Please ask a question relevant to the selected database."
            if trace is not None:
                trace.record_validation(
                    attempt=state.attempt,
                    duration_ms=validation_ms,
                    allowed=False,
                    statement_type=guard_result.statement_type,
                    limit_injected=False,
                    dry_run_passed=False,
                    rejection_reason="tableless_literal_reply",
                )
                trace.record_stage(
                    "SQL validation",
                    status="failed",
                    duration_ms=validation_ms,
                    details={
                        "summary": "Query did not reference any database tables.",
                        "sql_syntax": "passed",
                        "read_only_policy": "failed",
                        "dry_run": "skipped",
                    },
                )
            raise _TerminalStage(
                msg,
                hint_code="irrelevant_query",
                hint_message=_available_tables_hint(state.retrieved_ddl),
                clear_sql=True,
            )

        state.last_sql = guard_result.sql
        result["intent"] = guard_result.intent
        result["warnings"] = guard_result.warnings
        if trace is not None:
            trace.intent = guard_result.intent

        # Change-script mode: AST-validated only; NEVER run EXPLAIN or execute.
        if guard_result.intent == "change":
            validation_ms = (time.perf_counter() - started) * 1000
            if trace is not None:
                trace.record_validation(
                    attempt=state.attempt,
                    duration_ms=validation_ms,
                    allowed=True,
                    statement_type=guard_result.statement_type,
                    limit_injected=False,
                    dry_run_passed=True,
                )
                trace.record_stage(
                    "SQL validation",
                    status="passed",
                    duration_ms=validation_ms,
                    details={
                        "summary": "Change script validated (not executed).",
                        "sql_syntax": "passed",
                        "read_only_policy": "passed",
                        "dry_run": "skipped",
                    },
                )
            return state

        try:
            with (
                telemetry.span("sql_dry_run", attempt=state.attempt) if telemetry else _null_span()
            ):
                with _execution_connection() as connection:
                    dry_run(connection, state.last_sql or "")
        except PsycopgError as error:
            validation_ms = (time.perf_counter() - started) * 1000
            sqlstate = getattr(error, "sqlstate", None)
            if is_user_db and sqlstate in ("42P01", "42703"):
                result["stale_schema_error"] = True
            if is_user_db and (
                isinstance(error, psycopg.errors.QueryCanceled)
                or "statement timeout" in str(error).lower()
            ):
                raise DatabaseTimeoutError(
                    "Database dry-run timed out.", code="user_db_timeout"
                ) from error
            safe_reason = type(error).__name__ if is_user_db else str(error).splitlines()[0]
            if trace is not None:
                trace.record_validation(
                    attempt=state.attempt,
                    duration_ms=validation_ms,
                    allowed=True,
                    statement_type=guard_result.statement_type,
                    limit_injected=guard_result.limit_injected,
                    dry_run_passed=False,
                    rejection_reason=safe_reason,
                )
                trace.record_stage(
                    "SQL validation",
                    status="failed",
                    duration_ms=validation_ms,
                    details={
                        "summary": "Generated SQL failed database dry-run validation.",
                        "sql_syntax": "passed",
                        "read_only_policy": "passed",
                        "dry_run": "failed",
                    },
                )
            raise _RetryStage("dry_run_error", str(error).splitlines()[0]) from error

        validation_ms = (time.perf_counter() - started) * 1000
        if trace is not None:
            trace.record_validation(
                attempt=state.attempt,
                duration_ms=validation_ms,
                allowed=True,
                statement_type=guard_result.statement_type,
                limit_injected=guard_result.limit_injected,
                dry_run_passed=True,
            )
            summary = (
                "Passed read-only policy and dry-run checks (row limit applied)."
                if guard_result.limit_injected
                else "Passed read-only policy and dry-run checks."
            )
            trace.record_stage(
                "SQL validation",
                status="passed",
                duration_ms=validation_ms,
                details={
                    "summary": summary,
                    "sql_syntax": "passed",
                    "read_only_policy": "passed",
                    "dry_run": "passed",
                },
            )
        return state

    def execute_stage(state: RetryState) -> RetryState:
        if result.get("intent") == "change":
            return state
        started = time.perf_counter()
        try:
            with (
                telemetry.span("sql_execution", attempt=state.attempt)
                if telemetry
                else _null_span()
            ):
                with _execution_connection() as connection:
                    if pre_execute_check:
                        pre_execute_check(state.last_sql or "")
                    if is_user_db:
                        result["dataframe"] = execute(
                            connection,
                            state.last_sql or "",
                            settings.max_result_rows,
                            max_result_bytes=settings.user_db_max_result_bytes,
                            max_cell_bytes=settings.user_db_max_cell_bytes,
                        )
                    else:
                        result["dataframe"] = execute(
                            connection,
                            state.last_sql or "",
                            settings.max_result_rows,
                        )
        except RowCapExceeded as error:
            exec_ms = (time.perf_counter() - started) * 1000
            if trace is not None:
                trace.record_execution(duration_ms=exec_ms, error_type=type(error).__name__)
                trace.record_stage(
                    "Query execution",
                    status="failed",
                    duration_ms=exec_ms,
                    details={"summary": "The query exceeded the maximum allowed result size."},
                )
            raise _RetryStage("row_cap", str(error)) from error
        except PsycopgError as error:
            exec_ms = (time.perf_counter() - started) * 1000
            sqlstate = getattr(error, "sqlstate", None)
            if is_user_db and sqlstate in ("42P01", "42703"):
                result["stale_schema_error"] = True
            if is_user_db and (
                isinstance(error, psycopg.errors.QueryCanceled)
                or "statement timeout" in str(error).lower()
            ):
                raise DatabaseTimeoutError(
                    "The database query took too long to execute.", code="user_db_timeout"
                ) from error
            if is_user_db:
                # Postgres can quote a value from a row in its message. Gemini only gets the type.
                model_detail = f"{type(error).__name__} (SQLSTATE {sqlstate})"
                logger.warning(
                    "pipeline_execution_failed request_id=%s db=%s attempt=%d "
                    "error_type=%s sqlstate=%s",
                    get_request_id(),
                    db,
                    state.attempt,
                    type(error).__name__,
                    sqlstate,
                )
                user_message = "Query execution failed."
            else:
                detail = sanitize_log_detail(str(error)) or type(error).__name__
                model_detail = detail
                logger.warning(
                    "pipeline_execution_failed request_id=%s db=%s attempt=%d "
                    "error_type=%s detail=%r",
                    get_request_id(),
                    db,
                    state.attempt,
                    type(error).__name__,
                    detail,
                )
                user_message = (
                    "The database query took too long to execute."
                    if "statement timeout" in detail.lower()
                    else "Query execution failed."
                )
            if trace is not None:
                trace.record_execution(duration_ms=exec_ms, error_type=type(error).__name__)
                trace.record_stage(
                    "Query execution",
                    status="failed",
                    duration_ms=exec_ms,
                    details={"summary": user_message},
                )
            # Another query can fix a bad cast or a division by zero, but not a lost connection.
            if isinstance(error, (psycopg.DataError, psycopg.ProgrammingError)):
                raise _RetryStage(
                    "execution_error", user_message, model_detail=model_detail
                ) from error
            raise _TerminalStage(user_message) from error

        exec_ms = (time.perf_counter() - started) * 1000
        if trace is not None:
            trace.record_execution(duration_ms=exec_ms)
            trace.record_stage(
                "Query execution",
                status="completed",
                duration_ms=exec_ms,
            )
        return state

    return [retrieval_stage, generation_stage, gate_stage, execute_stage]


_CHANGE_SCRIPT_BANNER = "-- AI-generated, review before running.\n"
_CHANGE_SCRIPT_MESSAGE = (
    "SchemaDrill doesn't run changes yet. Review this and run it in the Neon SQL Editor."
)


def run_pipeline(
    question: str,
    db: str,
    *,
    settings: Settings | None = None,
    retrieve: Callable[..., list] | None = None,
    generate_sql: Callable[..., object] = generate,
    pre_execute_check: Callable[[str], None] | None = None,
    allowed_tables: set[str] | None = None,
    telemetry: PipelineTelemetry | None = None,
    trace: InternalTrace | None = None,
    api_key: SecretStr | None = None,
    routing: ModelRoutingState | None = None,
    tier: Literal["free", "byok"] | None = None,
    user_id: str | None = None,
    connection_summary: TenantConnectionSummary | None = None,
    raw_db_url: SecretStr | None = None,
    metrics: ReliabilityMetrics | None = None,
) -> QueryResult:
    settings = settings or get_settings()
    internal_trace = trace or InternalTrace(request_id=get_request_id(), db=db)
    internal_trace.started_at = time.perf_counter()
    internal_trace.tier = tier
    internal_trace.model = (
        routing.model_name if (routing and routing.model_name) else settings.model_name
    )
    if routing is not None:
        internal_trace.fallback_used = routing.fallback_used
    internal_trace.top_k = None if settings.full_schema_retrieval else settings.top_k
    internal_trace.fk_expansion = settings.enable_fk_expansion

    is_user_db = connection_summary is not None
    internal_trace.dataset_kind = "user_db" if is_user_db else "demo"
    if is_user_db:
        internal_trace.connection_id = connection_summary.id
        internal_trace.execution_mode = "user_db_read_only_transaction"
    else:
        internal_trace.execution_mode = (
            "read_only_role_and_transaction"
            if urlparse(settings.database_url).username == "schemadrill_readonly"
            else "read_only_transaction"
        )

    db_token = None
    parsed_connection_info: ParsedConnectionInfo | None = None
    if is_user_db:
        assert connection_summary is not None
        if raw_db_url is None:
            from app.connections import CredentialsError

            raise CredentialsError("Missing X-DB-Url header", code="db_credentials_required")
        # Decode credential once per request in the worker thread only.
        decoded_secret = SecretStr(unquote(raw_db_url.get_secret_value()))
        db_token = set_active_db_url(decoded_secret)
        parsed_connection_info = parse_and_validate_db_url(decoded_secret, settings=settings)
        if (
            parsed_connection_info.host.lower() != connection_summary.host.lower()
            or parsed_connection_info.database != connection_summary.database
            or parsed_connection_info.user != connection_summary.role_name
        ):
            reset_active_db_url(db_token)
            raise ConnectionMismatchError(
                "Provided credentials do not match stored connection host, database, or role."
            )

    if _is_obviously_unintelligible(question):
        return QueryResult(
            status="failed",
            reason="Please enter a clearer question about the selected database.",
            attempts=0,
            hint_code="needs_detail",
        )

    trace_token = set_current_trace(internal_trace)

    state = RetryState(question=question, attempt=1)
    failure_reason: str | None = None
    result: dict[str, object] = {}
    stages = build_pipeline_stages(
        question,
        db,
        settings,
        retrieve,
        generate_sql,
        pre_execute_check,
        result,
        allowed_tables,
        telemetry,
        internal_trace,
        api_key=api_key,
        routing=routing,
        user_id=user_id,
        connection_summary=connection_summary,
        parsed_connection_info=parsed_connection_info,
    )
    effective_attempt_budget = 1 if settings.disable_self_correction else settings.max_retries

    root_context = telemetry.span("pipeline", attempt=1) if telemetry else _null_span()
    try:
        with root_context as root_span:
            for attempt in range(1, effective_attempt_budget + 1):
                state.attempt = attempt
                internal_trace.attempts = attempt
                attempt_context = (
                    telemetry.span("attempt", attempt=attempt, parent_id=root_span)
                    if telemetry
                    else _null_span()
                )
                try:
                    with attempt_context as attempt_span:
                        if telemetry:
                            telemetry.default_parent_span_id = attempt_span
                        for stage in stages:
                            state = RetryState.model_validate(
                                stage(RetryState.model_validate(state))
                            )
                except _RetryStage as error:
                    failure_reason = error.detail
                    state.last_error = feedback(error.kind, error.model_detail)["content"]
                    if attempt < effective_attempt_budget:
                        internal_trace.record_pipeline_retry(error.kind)
                    logger.info(
                        "pipeline_stage_retry request_id=%s db=%s attempt=%d kind=%s detail=%r",
                        get_request_id(),
                        db,
                        attempt,
                        error.kind,
                        "[redacted_user_db]" if is_user_db else sanitize_log_detail(error.detail),
                    )
                    if telemetry:
                        telemetry.spans.append(
                            {
                                "span_id": uuid.uuid4().hex,
                                "parent_span_id": root_span,
                                "stage": "correction_feedback",
                                "duration_ms": 0.0,
                                "status": "success",
                                "attempt": attempt,
                                "error": None,
                            }
                        )
                    continue
                except _TerminalStage as error:
                    internal_trace.log_internal_telemetry(status="failed")
                    public_trace = build_public_execution_trace(internal_trace, finalize=True)
                    stale = bool(result.get("stale_schema_error"))
                    hint_code = error.hint_code or ("schema_maybe_stale" if stale else None)
                    hint_message = error.hint_message or (
                        "Schema may have changed since ingestion. Re-ingest this connection."
                        if stale
                        else None
                    )
                    return QueryResult(
                        status="failed",
                        sql=None if error.clear_sql else state.last_sql,
                        reason=str(error),
                        attempts=attempt,
                        hint_code=hint_code,
                        hint_message=hint_message,
                        execution_trace=public_trace,
                    )
                finally:
                    if telemetry:
                        telemetry.default_parent_span_id = None

                if result.get("intent") == "change":
                    if metrics is not None:
                        metrics.increment("change_scripts_generated")
                    banner_sql = f"{_CHANGE_SCRIPT_BANNER}{state.last_sql or ''}"
                    warnings = list(result.get("warnings") or [])  # type: ignore[arg-type]
                    internal_trace.log_internal_telemetry(status="success")
                    public_trace = build_public_execution_trace(internal_trace, finalize=True)
                    return QueryResult(
                        status="success",
                        kind="change_script",
                        executed=False,
                        sql=banner_sql,
                        warnings=warnings,
                        message=_CHANGE_SCRIPT_MESSAGE,
                        attempts=attempt,
                        execution_trace=public_trace,
                    )

                dataframe = result["dataframe"]
                columns = list(getattr(dataframe, "columns", []))
                to_dict = getattr(dataframe, "to_dict", None)
                rows = to_dict(orient="records") if callable(to_dict) else []
                internal_trace.record_execution(duration_ms=0.0, rows_returned=len(rows))
                internal_trace.record_stage(
                    "Query execution",
                    status="completed",
                    duration_ms=0.0,
                    details={"rows_returned": len(rows)},
                )
                with (
                    telemetry.span("result_serialization", attempt=attempt)
                    if telemetry
                    else _null_span()
                ):
                    table_markdown = dataframe.to_markdown(index=False)
                logger.info(
                    "pipeline_completed request_id=%s db=%s status=success attempts=%d rows=%d",
                    get_request_id(),
                    db,
                    attempt,
                    len(rows),
                )
                internal_trace.log_internal_telemetry(status="success")
                public_trace = build_public_execution_trace(internal_trace, finalize=True)
                return QueryResult(
                    status="success",
                    sql=state.last_sql,
                    table_markdown=table_markdown,
                    columns=[str(column) for column in columns],
                    rows=rows,
                    attempts=attempt,
                    execution_trace=public_trace,
                )

        logger.warning(
            "pipeline_completed request_id=%s db=%s status=failed attempts=%d detail=%r",
            get_request_id(),
            db,
            effective_attempt_budget,
            "[redacted_user_db]" if is_user_db else sanitize_log_detail(failure_reason),
        )
        internal_trace.log_internal_telemetry(status="failed")
        public_trace = build_public_execution_trace(internal_trace, finalize=True)
        stale = bool(result.get("stale_schema_error"))
        return QueryResult(
            status="failed",
            sql=state.last_sql,
            reason=failure_reason or "unknown pipeline failure",
            attempts=effective_attempt_budget,
            hint_code="schema_maybe_stale" if stale else None,
            hint_message=(
                "Schema may have changed since ingestion. Re-ingest this connection."
                if stale
                else None
            ),
            execution_trace=public_trace,
        )
    except Exception as error:
        internal_trace.log_internal_telemetry(status="error")
        public_trace = build_public_execution_trace(internal_trace, finalize=True)
        try:
            error._execution_trace = public_trace
        except (AttributeError, TypeError):
            pass
        raise
    finally:
        reset_current_trace(trace_token)
        if db_token is not None:
            reset_active_db_url(db_token)


@contextmanager
def _null_span() -> Iterator[None]:
    yield None
