# Module Reference

What each module does, checked at v0.8.0. For system diagrams and decisions see
[architecture.md](architecture.md); for endpoints see [api-reference.md](api-reference.md); for
settings see [configuration.md](configuration.md).

## Call paths

```text
Question        app.api.query -> app.services.query -> app.pipeline
                  -> app.retrieval -> app.embedding, app.db or the control-plane DB
                  -> app.prompting -> app.llm_client -> app.providers
                  -> app.sql_guard -> app.executor -> app.db or app.connections.validate

Connect a DB    app.api.connections -> app.connections.service
                  -> app.connections.validate      (URL, SSRF, TLS, role checks)
                  -> app.connections.ingest -> app.schema   (reads the tables)
                  -> app.connections.jobs                   (queues the embedding)

Ingest jobs     app.connections.worker -> app.connections.jobs, app.embedding

Demo ingestion  ingest.schema_ingest -> app.schema, app.embedding

Evaluation      evaluation.runner -> evaluation.live -> app.pipeline, evaluation.evaluator
                evaluation.run_benchmark -> evaluation.benchmark -> app.pipeline, evaluation.evaluator
                evaluation.evaluator -> evaluation.result_compare, app.sql_judge
```

## HTTP, configuration and contracts

| Module | Responsibility | Notes |
| --- | --- | --- |
| `app/main.py` | Creates the app: startup, request IDs, routers, frontend files | Startup preloads the embedding model, runs the reaper and starts the ingestion worker. Unhandled errors become a generic 500 |
| `app/api/` | Endpoints: `health`, `account`, `llm`, `connections`, `query` | Reads the request and calls a service. No business rules |
| `app/api/deps.py` | Settings, sign-in and credential headers for endpoints | Sign-in is checked before the request's fields, and adds new users to the database |
| `app/api/errors.py` | `ApiError`, its response, and the mapping from connection and Gemini failures | Endpoints and services raise `ApiError`; one handler builds the response. Logs only the code of a rejected connection string |
| `app/services/query.py` | Checks what a question targets, then runs the pipeline within the deadline | |
| `app/services/quota.py` | Free-tier, own-key and per-minute limits | Free queries are refused if the limiter is down, whatever `REDIS_FAIL_OPEN` says |
| `app/services/models.py` | Allowed models, chosen model, fallback and retry budget | |
| `app/services/slots.py` | Concurrency limits, in total and per user database | A timed-out query keeps its slots until its thread ends |
| `app/config.py` | `Settings`, `get_settings()`, request-scoped secrets | Chooses the control-plane URL. Holds the request ID, active LLM key and DB URL in context variables so logs can redact them |
| `app/models.py` | Pydantic contracts: requests, responses, `SqlResponse`, `RetryState`, `DDLBlock`, guard models | No I/O |
| `app/auth.py` | Neon Auth JWT verification | EdDSA and RS256 only; issuer and audience checked when configured |
| `app/tenant.py` | User provisioning and dataset access | Creates control-plane tables once per process, loads demo tables for new users. **Does not create embeddings** |
| `app/reliability.py` | Rate limiters, provider error classification, backoff, log sanitizing | `sanitize_log_detail()` shortens a message to one redacted line |
| `app/redaction.py` | Removes credentials from log output, stack traces included | `app/main.py` installs it at startup and tells it each request's credentials |
| `app/trace.py` | Internal telemetry and the sanitized public trace | Public stage details use an allowlist |
| `app/instrumentation.py` | Timing spans for benchmarks | Not used by the API |

## Query pipeline

| Module | Responsibility | Notes |
| --- | --- | --- |
| `app/pipeline.py` | Stages and the retry loop | See below |
| `app/retrieval.py` | Finds relevant tables | `PgVectorRetrievalProvider` (demos) and `TenantPgVectorRetrievalProvider` (user databases) |
| `app/embedding.py` | Local embedding model | One cached model per process |
| `app/schema.py` | `table_ddls()`: definition text for many tables at once | Used by both ingestion paths and full-schema retrieval |
| `app/prompting.py` | Prompts and retry feedback | Logs the message count, not the prompt |
| `app/llm_client.py` | Generation with retry, call budget and one sticky fallback model | |
| `app/providers/` | `LLMProvider` interface, Gemini, and the model-list cache | Anthropic and OpenAI are registered but unavailable. The cache key is an HMAC of the API key |
| `app/sql_guard.py` | Deterministic AST policy | No LLM and no network |
| `app/executor.py` | `EXPLAIN` and capped execution | Byte caps apply to user databases only |
| `app/db.py` | Read-only pool on `DATABASE_URL` (1 to 5 connections) | `SET TRANSACTION READ ONLY` on each use |
| `app/sql_judge.py` | AST equality, for evaluation | |

### Stages

`build_pipeline_stages()` returns four stages. Each takes and returns a validated `RetryState`.

1. **Retrieval** runs once per request. The tables found become the authorized set.
2. **Generation** rebuilds the prompt and calls the model. `irrelevant`, `needs_detail` or empty
   SQL ends the request with a hint.
3. **Gate** runs `guard_sql()`, rejects table-less text replies, then runs `EXPLAIN`.
4. **Execution** runs the guarded SQL with a row cap.

Before any stage, a question with fewer than two letters or digits is rejected without a model
call.

| Outcome | Retried |
| --- | --- |
| SQL doesn't parse, guard rejects it, `EXPLAIN` fails, row or byte cap exceeded | Yes |
| Other execution error, off-topic or unclear question, change request on a demo | No |
| Timeout on a user database | No, `504` |

Each retry replaces `last_sql` and `last_error`, so prompts don't grow. A change script on a user
database passes the guard and is returned without `EXPLAIN` or execution. `EXPLAIN` and execution
each open a new connection to a user database.

### SQL guard

Reads, in order: parse; exactly one statement; `SELECT` or a set operation; no mutation, DDL,
locking or command node anywhere; no blocked function; every physical table authorized (CTE names
resolved by scope); `LIMIT` an integer literal within the cap, added if missing.

Change scripts (user databases only): at most 10 statements, all changes, no `COPY`, `GRANT`,
`SET` or transaction commands, no blocked functions, and only authorized or newly created tables.
Warnings are added for destructive statements.

On user databases, reads may also use a short allowlist of `information_schema` and `pg_catalog`
views. Rejections shown to users don't name restricted tables.

## User database connections

| Module | Responsibility |
| --- | --- |
| `app/connections/validate.py` | Parses the URL, allows only configured hosts on port 5432, checks every resolved address, pins one, connects with `verify-full` TLS in a read-only transaction, and checks that the role is read-only |
| `app/connections/service.py` | Connection lifecycle: create, list, get, re-ingest, delete, and the reaper |
| `app/connections/ingest.py` | `read_table_definitions()`: reads the DDL of every table the role can see |
| `app/connections/jobs.py` | The ingestion queue: add, claim, renew, finish, fail and release a job |
| `app/connections/worker.py` | `IngestWorker`: one background thread per server that embeds queued tables and writes `tenant_schema_embeddings` |

When this runs, its limits, its failure behaviour and known problems are in
[ingestion.md](ingestion.md).

## Ingestion and SQL scripts

| File | Responsibility |
| --- | --- |
| `ingest/schema_ingest.py` | Command that embeds one demo schema into `schema_embeddings` |
| `scripts/init.sql` | pgvector, the read-only role, `schema_embeddings` and its HNSW index |
| `scripts/tenant.sql` | `users`, `user_datasets`, and revoking the serving role's access |
| `scripts/tenant_connections.sql` | `tenant_connections`, `tenant_schema_embeddings`, `ingest_jobs`, and revoking access |
| `scripts/load_demo_dbs.sql` | Chinook tables and data |
| `scripts/load_benchmark_datasets.sql` | E-commerce, organization and complex synthetic tables and data |

Compose runs `init.sql`, `tenant.sql` and `load_demo_dbs.sql` when its volume is created. The app applies both tenant
scripts on first sign-in, and loads both dataset scripts for each new user.

## Frontend (`frontend/src/`)

| File | Responsibility |
| --- | --- |
| `App.jsx` | Main page, session handling, query form and results |
| `auth.ts` | Neon Auth client, token refresh, cross-tab sign-out, draft preservation |
| `services/api.ts` | API client, timeouts, 401 retry, error events |
| `llmKey.ts` | LLM key in memory only; model preferences in `sessionStorage` |
| `ingestStatus.js` | Messages for a connection that is being prepared or has failed |
| `dbCreds.js` | Connection strings, **including passwords**, in memory and `sessionStorage` |
| `components/ConnectionsModal.jsx` | Connect, re-ingest, reconnect and disconnect |
| `components/SettingsModal.jsx` | LLM key and model selection |
| `components/ExecutionTraceDrawer.jsx` | Execution trace |
| `utils/export.ts` | CSV and PDF export |

## Evaluation

| Module | Responsibility |
| --- | --- |
| `evaluation/evaluator.py` | Runs gold and generated SQL and records both outcomes |
| `evaluation/result_compare.py` | Compares results: column count and order matter, row order doesn't, duplicates kept, numbers normalized. Names matter only if both results are empty |
| `evaluation/models.py` | Reporting models |
| `evaluation/live.py` | Live runner that writes JSONL |
| `evaluation/live_matrix.py` | Runs the 2×2 retry and foreign-key matrix |
| `evaluation/check_database.py` | Infrastructure check: pgvector, HNSW, Chinook tables and lookup latency. Not SQL accuracy |
| `evaluation/runner.py` | Dataset-facing command: live, or `--gold-as-generated` without an LLM |
| `evaluation/run_benchmark.py`, `benchmark.py` | Instrumented runs, repetitions, and five configurations including full schema |
| `evaluation/datasets.py` | Dataset registry and the `/api/datasets` catalog |
| `evaluation/bird/load.sh` | Downloads BIRD Mini-Dev and loads it into its own database, one schema per BIRD database |
| `evaluation/bird/loader.py` | Reads BIRD's questions and picks a fair sample |
| `evaluation/bird/run.py` | Asks at a steady pace, saves each answer, continues unfinished runs, and checks BIRD's own answers first |
| `evaluation/bird/score.py` | BIRD's scoring rule, 95% ranges and the report |

| Questions | Count |
| --- | --- |
| `evaluation/chinook/questions.json` (Chinook) | 23 |
| `evaluation/chinook/cases.json` (deploy gate) | 5 |
| E-commerce (version 2), organization, complex synthetic | 6 each |

## CI and deployment

| Workflow | Jobs |
| --- | --- |
| `.github/workflows/ci.yml` | **Frontend:** install, audit, build. **Quality:** Ruff, Black, pytest. **Docker/Postgres:** image build, pgvector check, foreign-key tests as a `SELECT`-only role, Chinook ingestion, gold-SQL evaluations, optional live evaluation, health check |
| `.github/workflows/bird.yml` | BIRD accuracy, started by hand. A daily timer only continues an unfinished run |
| `.github/workflows/codeql.yml` | CodeQL for Actions, JavaScript/TypeScript and Python, pinned to v4.39.1 |
| `cloudbuild.yaml` | Build, pytest in the image, live Chinook evaluation that must score 100%, push, deploy to Cloud Run |

Gold-SQL evaluations check the evaluator and fixtures, not model quality. Deployment doesn't run
ingestion.
