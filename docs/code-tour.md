# Code tour

Two walks through the code: one question, then one new connection. Open the files alongside. For the reasons behind it all, see
[decisions](decisions.md).

## One question

You ask *"How many albums does each artist have?"* and the page sends `POST /query`.

**1. Who is asking?** [`query()`](../app/api/query.py) is the endpoint. Before it runs, [`current_user()`](../app/auth.py) checks
the sign-in token, [`enforce_request_limit()`](../app/services/quota.py) counts the request, and
[`provision_user()`](../app/tenant.py) sets up new users.

**2. Which database?** [`resolve_target()`](../app/services/query.py) finds the demo dataset or your connection. This is where
someone else's connection becomes a 404, before anything counts against your quota.

**3. Is there room?** [`enforce_query_quota()`](../app/services/quota.py) counts it against your hourly, daily or per-minute limit.
[`query_slots()`](../app/services/slots.py) limits how many questions run at once. A question that takes too long keeps its slot
until its thread has really ended, because it's still using the database.

**4. Start the pipeline.** [`run_query()`](../app/services/query.py) starts [`run_pipeline()`](../app/pipeline.py) in a thread and
waits up to 90 seconds. The pipeline is four functions in a row, made by [`build_pipeline_stages()`](../app/pipeline.py). Each takes
a [`RetryState`](../app/models.py) and returns it.

| Stage | What it does | Main code |
| --- | --- | --- |
| Retrieve | Takes every table of a small database. In a big one, turns the question into a vector and finds the 6 closest. Happens once | [`embed_query()`](../app/embedding.py), [`PgVectorRetrievalProvider`](../app/retrieval.py) or [`TenantPgVectorRetrievalProvider`](../app/retrieval.py) |
| Generate | Writes the prompt and asks Gemini for an [`SqlResponse`](../app/models.py) | [`messages_for_retry()`](../app/prompting.py), [`generate()`](../app/llm_client.py), [`GeminiProvider`](../app/providers/gemini.py) |
| Gate | Checks the SQL, then has Postgres plan it without running it | [`guard_sql()`](../app/sql_guard.py), [`dry_run()`](../app/executor.py) |
| Execute | Runs it and stops at 1,000 rows | [`execute()`](../app/executor.py) |

**5. What if a stage fails?**

| What happened | Then |
| --- | --- |
| The SQL can't be parsed, the guard refuses it, `EXPLAIN` fails, or the result is too big | Back to Generate with the SQL and the reason. Two tries by default |
| The question is off-topic or unclear | Ends with a hint. A question with fewer than two letters or digits never reaches Gemini |
| You asked to change data on a demo | Ends. There's nothing to change |
| You asked to change data on your own database | You get a script. It's checked, but not planned or run |
| It fails on a value in the data, such as a division by zero | Back to Generate. For your own database, Gemini only gets the type of error |
| It takes too long, or the connection is lost | Ends |
| Gemini is busy | [`call_with_provider_retry_sync()`](../app/reliability.py) waits and asks again, then tries your fallback model if you chose one |

**6. The answer.** [`build_public_execution_trace()`](../app/trace.py) decides what "Show details" may show. It works from a list of
allowed fields, so a new internal field stays internal until someone adds it.

### Inside the guard

[`guard_sql()`](../app/sql_guard.py) stops at the first problem:

1. Can it be parsed as PostgreSQL?
2. Is it exactly one statement, and a `SELECT` or a `UNION`, `INTERSECT` or `EXCEPT` of them?
3. Does anything in the tree write, lock, or change settings? [`_disallowed_mutation_operation()`](../app/sql_guard.py)
4. Does it call a blocked function? [`_blocked_functions()`](../app/sql_guard.py)
5. Is every real table on the list? [`_physical_tables()`](../app/sql_guard.py), [`_check_table_policy()`](../app/sql_guard.py)
6. Is there a `LIMIT` of at most 1,000? If there's none, it adds one.

On your own database, it also allows a few catalog views, such as `information_schema.columns`. Change scripts follow a second
path in the same function, with at most 10 statements.

## One new connection

You paste a connection string, pick a schema and click **Connect & Ingest**.

**1. Is the address safe?** [`create_connection()`](../app/api/connections.py) hands the string to
[`parse_and_validate_db_url()`](../app/connections/validate.py).

**2. Seen this before?** [`start_connection()`](../app/connections/service.py) looks for an earlier request with the same key, and
checks the limit of 3.

**3. Read the tables.** [`connect_user_db()`](../app/connections/validate.py) connects,
[`verify_readonly_role()`](../app/connections/validate.py) turns away roles that can write, and
[`read_table_definitions()`](../app/connections/ingest.py) describes each table with [`table_ddls()`](../app/schema.py). This is the
last time the connection string is used.

**4. Save both.** Under a lock, the connection and its job go into one transaction with [`add_job()`](../app/connections/jobs.py).
The answer is `202` and the address of the job.

**5. The worker.** [`IngestWorker`](../app/connections/worker.py) is one thread per server. It takes the job with
[`claim_job()`](../app/connections/jobs.py), turns each definition into a vector with [`embed_passage()`](../app/embedding.py), and
saves them all with [`finish_job()`](../app/connections/jobs.py).

**6. If it fails,** [`fail_job()`](../app/connections/jobs.py) puts the job back for 10 seconds, then for 60. After the third time the
connection is marked `failed`, and the page offers to re-ingest.

More on this, with the limits and a timeline of a dying server: [ingestion](ingestion.md).

## Where everything else is

| Looking for | Look in |
| --- | --- |
| Startup, request IDs | [`app/main.py`](../app/main.py) |
| Every setting | [`app/config.py`](../app/config.py), explained in [configuration](configuration.md) |
| Error codes | [`app/api/errors.py`](../app/api/errors.py), listed in the [API reference](api-reference.md#errors) |
| Cleaning the logs | [`app/redaction.py`](../app/redaction.py) |
| Which model may be used | [`plan_models()`](../app/services/models.py) |
| Other model providers | [`LLMProvider`](../app/providers/base.py). Only Gemini is built |
| Tables and permissions | [`scripts/`](../scripts/) |
| Loading the demo tables into the search | [`ingest_schema()`](../ingest/schema_ingest.py) |
| Measuring accuracy | [`evaluation/`](../evaluation/README.md) |

The page is a small React app in [`frontend/src/`](../frontend/src/):

| File | What it does |
| --- | --- |
| [`App.jsx`](../frontend/src/App.jsx) | The main page |
| [`services/api.ts`](../frontend/src/services/api.ts) | Every call to the server, with timeouts and one new try after an expired token |
| [`auth.ts`](../frontend/src/auth.ts) | Sign-in, sign-out in all tabs, and keeping your draft question while you sign in again |
| [`dbCreds.js`](../frontend/src/dbCreds.js), [`llmKey.ts`](../frontend/src/llmKey.ts) | Where your connection strings and Gemini key are kept |
| [`ConnectionsModal.jsx`](../frontend/src/components/ConnectionsModal.jsx) | Connecting, re-ingesting and disconnecting |
| [`export.ts`](../frontend/src/utils/export.ts) | CSV and PDF, made in the browser. CSV cells that a spreadsheet would run as a formula are defused |

## Which test covers it?

| To check | Run |
| --- | --- |
| The guard | [`tests/test_sql_guard.py`](../tests/test_sql_guard.py) |
| The retry loop and prompts | [`tests/test_pipeline.py`](../tests/test_pipeline.py), [`tests/test_prompting.py`](../tests/test_prompting.py) |
| The queue, with real Postgres | [`tests/test_ingest_jobs_postgres.py`](../tests/test_ingest_jobs_postgres.py), [`tests/test_ingest_postgres.py`](../tests/test_ingest_postgres.py) |
| Requests arriving together | [`tests/test_connection_limit_postgres.py`](../tests/test_connection_limit_postgres.py), [`tests/test_signup_postgres.py`](../tests/test_signup_postgres.py) |
| Credentials in logs | [`tests/test_log_redaction.py`](../tests/test_log_redaction.py) |
| These docs | [`tests/test_docs.py`](../tests/test_docs.py): every link works, and every function named here exists in its file |
