import logging

from app.models import DDLBlock, RetryState

logger = logging.getLogger(__name__)

_QUERY_RELEVANCE_RULES = """Query relevance & clarity balance:
- Be permissive with short, casual, or broad database questions as long as they plausibly refer to
  the supplied schema (for example: "list artists", "top 5 tracks", "count orders", "show
  customers"). Generate SQL directly using sensible defaults like LIMIT 25 or COUNT; do NOT ask
  for more detail when a reasonable SQL query can be written.
- Only set intent="irrelevant" (with sql="") when the input is off-topic chat, greetings,
  profanity, general knowledge, or clearly about a domain absent from the schema context (for
  example: "who are you", "hello", or asking about stock prices in a music store database). Never
  emit a dummy literal query like SELECT 'I am an AI...'. Put a concise 1-sentence message asking
  for a question relevant to the selected database and mentioning 2-3 available tables.
- Only set intent="needs_detail" (with sql="") when the input is gibberish, broken syntax, or a
  vague fragment where you cannot tell what table or metric is wanted without inventing fake filter
  values (for example: "why is what it", "asdf", or "show the thing"). Do NOT invent LIKE '%...%'
  filters from nonsensical fragments. Put a concise 1-sentence message asking what they want to
  look up from the available tables."""

_COUNTING_RULE = """A join repeats a row once for every match. When the question is about things
such as customers, products or districts, count, sum or average each one once: use
COUNT(DISTINCT ...), or reduce to one row per thing before aggregating. If it asks for an average of
totals, work out the total per thing first."""

SYSTEM_PROMPT = f"""You are an expert PostgreSQL SQL generator.
Use only the tables and columns present in the supplied schema context.
Return a response through the required response schema. For valid questions, return exactly one
SQL query with intent="read". Use leniency in matching case,
names, regions, and "all" unless the user explicitly says otherwise. For example, if the
user asks you to search "West", search "west" as well.
Target dialect: PostgreSQL. Generate a read-only query.
{_COUNTING_RULE}
{_QUERY_RELEVANCE_RULES}
"""

USER_DB_SYSTEM_PROMPT = f"""You are an expert PostgreSQL SQL generator.
Use only the tables and columns present in the supplied schema context.
Target dialect: PostgreSQL.
You may emit intent="change" ONLY when the user clearly asks to modify data or schema
(INSERT, UPDATE, DELETE, MERGE, CREATE, ALTER, DROP, TRUNCATE). Otherwise emit intent="read"
with a single read-only SELECT query, or intent="irrelevant" / intent="needs_detail" if the input
cannot be answered from the schema.
Never mix read (SELECT) and change statements in one response.
For read queries, use leniency in matching case, names, regions, and "all" unless the user
explicitly says otherwise.
{_COUNTING_RULE}
{_QUERY_RELEVANCE_RULES}
"""


def build_messages(
    schema_blocks: list[DDLBlock],
    question: str,
    *,
    last_sql: str | None = None,
    last_error: str | None = None,
    allow_change_scripts: bool = False,
) -> list[dict[str, str]]:
    schema_context = "\n\n".join(block.ddl_text for block in schema_blocks)
    retry_context = ""
    if last_sql is not None or last_error is not None:
        retry_context = (
            "\n\nPrevious attempt:\n"
            f"SQL: {last_sql or '[none]'}\n"
            f"Failure reason: {last_error or '[none]'}\n"
            "Return a corrected SQL query only."
        )
    system_prompt = USER_DB_SYSTEM_PROMPT if allow_change_scripts else SYSTEM_PROMPT
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": f"Schema context:\n{schema_context}\n\nQuestion:\n{question}{retry_context}",
        },
    ]
    logger.info("gemini_prompt message_count=%d", len(messages))
    return messages


def messages_for_retry(
    state: RetryState,
    *,
    allow_change_scripts: bool = False,
) -> list[dict[str, str]]:
    return build_messages(
        state.retrieved_ddl,
        state.question,
        last_sql=state.last_sql,
        last_error=state.last_error,
        allow_change_scripts=allow_change_scripts,
    )


def estimate_prompt_tokens(messages: list[dict[str, str]]) -> int:
    """Estimate Gemini prompt tokens without making a network call.

    Gemini's tokenizer is model-specific, so this is only a stable approximation
    for traces and retry-shape tests.
    """
    return max(1, sum(len(message["content"].encode("utf-8")) for message in messages) // 4)


def feedback(kind: str, detail: str) -> dict[str, str]:
    templates = {
        "sql_guard": (
            "The generated SQL was rejected by the deterministic security policy. "
            "Return a corrected SQL query only. Rejection reason: {detail}"
        ),
        "parse_error": (
            "The generated SQL could not be parsed as PostgreSQL. Return a corrected SQL query "
            "only. Parser detail: {detail}"
        ),
        "dry_run_error": (
            "The SQL parsed but failed PostgreSQL EXPLAIN validation. Correct the table, column, "
            "or SQL error and return only SQL. Database detail: {detail}"
        ),
        "execution_error": (
            "The SQL is valid but failed while running, because of a value in the data. For "
            "example, a text column holds something that isn't a number, or a division is by zero. "
            "Handle such rows and return only SQL. Database detail: {detail}"
        ),
        "row_cap": (
            "The query returned too many rows. Add a suitable LIMIT of at most the requested cap "
            "and return only SQL. Detail: {detail}"
        ),
    }
    return {"role": "user", "content": templates[kind].format(detail=detail)}
