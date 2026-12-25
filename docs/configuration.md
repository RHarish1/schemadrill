# Configuration Reference

Every setting in `app/config.py` (`Settings`). Set each as an environment
variable with the upper-case name, or in `.env`. Environment variables override `.env`. Lists are
JSON, for example `ALLOWED_DB_HOST_SUFFIXES='[".neon.tech"]'`. Settings are read once per process.

## Databases

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | Local `schemadrill_readonly` | Serving pool: demo retrieval and model-generated SQL |
| `INGEST_DATABASE_URL` | Local `schemadrill_admin` | Demo ingestion, and the control plane when the rule below matches |

`Settings.control_plane_database_url` chooses the connection for users, datasets, connections and
tenant embeddings:

- It uses `INGEST_DATABASE_URL` when `DATABASE_URL` logs in as `schemadrill_readonly` **and** both
  hosts match, ignoring `-pooler.`.
- Otherwise it uses `DATABASE_URL`. If that role can't write, sign-in provisioning and connections
  fail.

| Role | Can do |
| --- | --- |
| `schemadrill_readonly` | `SELECT` on demo schemas and `schema_embeddings`. No access to user or connection tables |
| Control-plane role | Create and write the control-plane tables. Today this is an owner role |

Deploy with `DATABASE_URL` as `schemadrill_readonly`. If it is an owner role, model-generated SQL
on demo data runs with owner rights, protected only by the guard and the read-only transaction.

## Authentication

| Variable | Default | Purpose |
| --- | --- | --- |
| `NEON_AUTH_JWKS_URL` | empty | Public keys. Without it, requests with a token return `503` |
| `NEON_AUTH_ISSUER` | empty | Expected issuer; its origin is also accepted. **Empty disables the issuer check** |
| `NEON_AUTH_AUDIENCE` | empty | Expected audience. **Empty disables the audience check** |

The frontend build reads `VITE_NEON_AUTH_URL` (sign-in) and `VITE_API_BASE_URL` (empty means same
origin).

## Model and free tier

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | empty | Server key for the free tier |
| `MODEL_NAME` | `gemini-3.1-flash-lite` | Default model |
| `THINKING_LEVEL` | empty | How much `MODEL_NAME` thinks before it answers: `minimal`, `low`, `medium` or `high`. Empty is Google's default, `minimal` for this model. More thinking is slower and costs more. Models that users pick keep their own default |
| `FREE_TIER_MODEL` | empty | Free-tier model; empty uses `MODEL_NAME` |
| `FREE_TIER_HOURLY_LIMIT` | 5 | Per user |
| `FREE_TIER_DAILY_LIMIT` | 15 | Per user |
| `FREE_TIER_GLOBAL_DAILY_LIMIT` | 300 | All users |
| `FREE_TIER_MAX_RETRIES` | 2 | Cap on self-correction retries |
| `FREE_TIER_PROVIDER_MAX_ATTEMPTS` | 2 | Provider attempts per generation |
| `ALLOW_FREE_TIER_ON_USER_DB` | `false` | Allow user-database queries without BYOK |
| `BYOK_RATE_LIMIT_PER_MINUTE` | 30 | Per user |
| `KEY_VALIDATE_LIMIT` | 5 | Key validations per user per minute |
| `LLM_KEY_FINGERPRINT_PEPPER` | empty | HMAC key for the model-list cache; empty uses a random value per process |
| `GEMINI_FALLBACK_MODELS` | four Gemini models | Listed when Gemini is unavailable during validation |

## Provider calls and deadlines

| Variable | Default | Purpose |
| --- | --- | --- |
| `QUERY_DEADLINE_SECONDS` | 90 | Whole-query deadline |
| `MAX_TOTAL_PROVIDER_CALLS` | 12 | Provider calls per request, including fallback |
| `PROVIDER_MAX_ATTEMPTS` | 3 | Attempts per generation (BYOK) |
| `PROVIDER_BACKOFF_BASE_SECONDS` | 0.5 | First delay, doubled each time |
| `PROVIDER_BACKOFF_MAX_SECONDS` | 8 | Longest backoff before `Retry-After` and jitter |
| `PROVIDER_BACKOFF_JITTER_SECONDS` | 0.1 | Random extra delay |
| `PROVIDER_TIMEOUT_SECONDS` | 30 | One provider call |

## Retrieval and execution

| Variable | Default | Purpose |
| --- | --- | --- |
| `EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | Must produce 384 dimensions. Re-ingest after changing it |
| `PRELOAD_EMBEDDING_MODEL` | `true` | Load at startup |
| `RETRIEVAL_BACKEND` | `pgvector` | Demo retrieval backend; the only one available |
| `FULL_SCHEMA_RETRIEVAL` | `false` | Send every table, whatever the size |
| `FULL_SCHEMA_MAX_CHARS` | 20000 | Send every table if the schema's definitions fit in this many characters. Otherwise, use vector search. 0 always searches |
| `MAX_RESULT_ROWS` | 1000 | Row cap, and the guard's maximum `LIMIT` |

These are **replaced by the request on `POST /query`**. They only apply to the small evaluation commands. BIRD uses the defaults
of `POST /query` instead:

| Variable | Default | Replaced by |
| --- | --- | --- |
| `TOP_K` | 6 | `top_k` |
| `ENABLE_FK_EXPANSION` | `false` | `fk_expansion` |
| `MAX_RETRIES` | 3 | `1 + max_retries`. Here it means **total attempts** |
| `DISABLE_SELF_CORRECTION` | `false` | `true` when `max_retries` is 0 |

## User database connections

| Variable | Default | Purpose |
| --- | --- | --- |
| `ALLOWED_DB_HOST_SUFFIXES` | `[".neon.tech"]` | Hosts users may connect to |
| `USER_DB_CONNECT_TIMEOUT_SECONDS` | 10 | Per attempt. There are two, a second apart, because a sleeping Neon database needs time to wake |
| `USER_DB_STATEMENT_TIMEOUT_MS` | 15000 | Statement and idle-in-transaction timeouts |
| `CONNECTION_TTL_HOURS` | 24 | Connection lifetime |
| `MAX_CONNECTIONS_PER_USER` | 3 | Failed and expired connections don't count |
| `MAX_TABLES_PER_CONNECTION` | 200 | Ingestion limit |
| `CONNECTION_MUTATION_LIMIT` | 10 | Create, re-ingest and delete calls per minute |
| `USER_DB_MAX_RESULT_BYTES` | 1048576 | Result size |
| `USER_DB_MAX_CELL_BYTES` | 65536 | Single value size |
| `MAX_CONCURRENT_USER_DB_QUERIES_PER_USER` | 2 | Per instance |
| `ALLOW_PRIVATE_DB_HOSTS_FOR_TESTS` | `false` | **Disables host, private-address and strict TLS checks.** Tests only. Startup fails if set with `ENVIRONMENT=production` |
| `ENVIRONMENT` | `development` | Used only by the check above, so set it to `production` in production |

## Redis, concurrency and logging

| Variable | Default | Purpose |
| --- | --- | --- |
| `REDIS_URL` | empty | Shared rate limits. Empty uses memory per instance |
| `REDIS_FAIL_OPEN` | `false` | Allow requests if Redis fails. Never applies to free-tier queries, or to `RATE_LIMIT_REQUESTS`, which is always skipped |
| `MAX_CONCURRENT_QUERIES` | 8 | Per instance |
| `CONCURRENCY_WAIT_SECONDS` | 0.05 | Wait for a slot before `503` |
| `LOG_LEVEL` | `INFO` | Root log level |
| `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS` | 60, 60 | All signed-in requests per user, per window. Skipped if Redis fails |

`.env.example` lists only the common settings.

## Tests and `.env`

Most tests ignore `.env`, but `test_schemadrill_readonly_denied_on_tenant_connections` connects to
the `DATABASE_URL` in it. Override it when `.env` points at a real database:

```sh
DATABASE_URL=postgresql://schemadrill_readonly:schemadrill@localhost:1/none \
  .venv/bin/python -m pytest -q
```

With no reachable database, that test checks the SQL file instead. With a reachable one, it passes only if `DATABASE_URL` logs in
as `schemadrill_readonly` and the tables from `scripts/tenant_connections.sql` exist.

The tests in the `*_postgres.py` files need `TEST_DATABASE_ADMIN_URL` set to a disposable database, and are skipped otherwise.
