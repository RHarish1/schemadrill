# Solution Design

What was designed, what was built, and what is still planned. Section numbers are stable because
other documents refer to them. Each section says its status; checked against the code at v0.8.0.

| Section | Status |
| --- | --- |
| 1. Credentials | Shipped, with a different design |
| 2. Tenant isolation | Shipped for user databases |
| 3. Connecting safely | Shipped |
| 4. Dead or expired credentials | Partly shipped |
| 5. Multiple LLM providers | Interface and Gemini shipped |
| 6. Ingestion and embeddings | Shipped, simpler than planned |
| 7. CSV and PDF export | Shipped (details in 17) |
| 8. CSV / Excel upload | Planned |
| 9. Secrets out of plain env vars | Shipped |
| 10. Control-plane grants | Partly shipped |
| 11. Google sign-in and sessions | Shipped |
| 12. Cost and abuse | Partly shipped |
| 13 to 19 | Shipped decisions |

## 1. Credentials: nothing stored on the server (shipped)

**Problem:** SchemaDrill needs a user's database password and LLM key to do its work, but a leak of
its own database must not expose them.

**Decision:** Don't store them. The browser holds them and sends them with each request, in
`X-DB-Url` and `X-LLM-Api-Key`. The server keeps them in request-scoped memory only.

| | LLM key | Database connection string |
| --- | --- | --- |
| In the browser | JavaScript memory only, lost on reload | Memory **and `sessionStorage`**, including the password |
| On the server | Request memory | Request memory |
| Stored in the database | Nothing | Label, host, database, role, schemas, status |

- Both are wrapped in `SecretStr`, and [kept out of the logs](#keeping-credentials-out-of-the-logs).
- **Trade-off:** users paste credentials again in each new tab, and after a reload for the LLM key.
  The connection string in `sessionStorage` is readable by any script on the page, so the read-only
  role is what limits the damage.
- **Alternative rejected:** encrypting secrets with Cloud KMS envelope encryption, behind a
  `SecretStore` interface, in `llm_keys` and `connections` tables. This was the original plan. It
  makes the server a custodian of secrets and adds cost and key management, which a free project
  doesn't need. None of it was built.

### Keeping credentials out of the logs

| Layer | Where | Catches | Misses |
| --- | --- | --- | --- |
| Don't write it | `app/api/errors.py` logs only the code of a rejected connection string | Pieces of a password. With an unencoded `/` or `@`, one can end up as the "host" | Unexpected errors |
| Filter the output | `app/redaction.py` wraps every log formatter | This request's own credentials, and anything shaped like one, in any log line or stack trace | Pieces, and passwords under 6 characters outside a connection string |

- The filter covers handlers that exist at startup, including Uvicorn's.
- **Trade-off:** the log doesn't say why a connection string was rejected. The user sees the reason.
- `tests/test_log_redaction.py` tests the first layer with the filter switched off.

## 2. Tenant isolation (shipped for user databases)

**Problem:** users must not see or query each other's databases, schemas or embeddings.

**As built:**
- `tenant_schema_embeddings` is separate from the demo table `schema_embeddings`, and is keyed on
  `(connection_id, schema_name, table_name)`. The original plan added `connection_id` to
  `schema_embeddings`; a separate table keeps the serving role away from tenant data entirely.
- Every retrieval filters on `connection_id`, `user_id` and schema.
- `get_connection()` requires the caller's `user_id` and returns 404 for anyone else's connection,
  so IDs can't be probed.
- The request names a connection and a schema. The schema must be one ingested for that connection.
- The connection string does come from the client, but its host, database and role must match the
  stored connection.
- Vector search on tenant data is an exact scan, so results can't be lost to other tenants' rows in
  a shared approximate index.

**Not isolated:** demo schemas are shared by everyone. `user_datasets` controls who may query which
one. That is acceptable for read-only demo data.

**Tests:** ownership and permission tests use mocks; the database-permission test falls back to
checking the SQL text when no database is available. There is no CI test with two real users.

## 3. Connecting to a user's database safely (shipped)

**URL and SSRF checks** (`app/connections/validate.py`):
- Parsed with `urlparse`. Only `postgres`/`postgresql`, only hosts ending in an allowed suffix
  (`.neon.tech`), only port 5432, no IP literals, and only the `sslmode` and `channel_binding`
  options.
- Every resolved IPv4 and IPv6 address must be public. One is pinned through `hostaddr`, preferring
  IPv4, while `host` keeps the name for TLS. DNS is checked again just before connecting.
- Always `sslmode=verify-full`, with an explicit CA bundle.

**Role check:** `verify_readonly_role()` rejects superusers, `CREATEDB` and `CREATEROLE` roles,
direct members of `neon_superuser`, `pg_write_all_data` or `pg_database_owner`, owners of tables in
the selected schemas, and roles with `INSERT`, `UPDATE`, `DELETE` or `TRUNCATE` there. The error
includes SQL to create a suitable role.
- It runs at inspect (role attributes and membership only, because no schemas are selected yet),
  create and re-ingest, **not on each query**.
- It doesn't cover column-level grants, functions, sequences or schema `CREATE`.
- The original plan classified roles and warned owners. Rejecting them is simpler and safer.

**Query-time protection:** AST guard, read-only transaction, statement and idle timeouts, row,
result and cell caps, and 2 concurrent queries per user.

**Connections:** one new connection per operation, no tenant pools. This avoids keeping credentials
alive in memory, at the cost of connection time. A pool cache was planned and not built.

**Cold starts:** one retry after a second. The planned three-step backoff and `database_waking`
status were not built.

## 4. Dead or expired credentials (partly shipped)

**As built:** errors are mapped when they happen, and nothing is stored.

| Cause | Response | What the UI offers |
| --- | --- | --- |
| Login failed, or role not read-only | `403 db_credentials_rejected` | Drops the string, asks for a new one |
| String for another database | `403 connection_mismatch` | Reconnect |
| String missing in this tab | `403 db_credentials_required` | Reconnect |
| Host not found or unreachable | `503 user_db_unreachable` | Retry |
| Timeout | `504 user_db_timeout` | Retry |
| Connection expired | `409 schema_stale` | Re-ingest |
| Gemini rejected the key | `403 invalid_llm_key` | Drops the key, opens settings |
| Gemini quota | `429` | Wait, or change model or key |
| Gemini unavailable | `503` after retries and fallback | Try again later |

- Database failures are recognized from error text ("timeout", "password authentication failed",
  "role"), not from SQLSTATE codes as first planned. Other text is reported as unreachable.
- An expired connection may already have been cleaned up, and re-ingesting it then returns 404
  ([details](ingestion.md#known-problems)).

**Not built:** stored health states such as `needs_reconnect`, a "check connection" button,
fallback across several saved keys, and saving failed questions for retry.

## 5. Multiple LLM providers (interface and Gemini shipped)

**As built** (`app/providers/`):
- The `LLMProvider` protocol has `validate_key`, `list_models` and `generate`. `GeminiProvider` uses
  Instructor to return a validated `SqlResponse`.
- Credentials are passed per request, and `ModelRoutingState` carries the model, fallback, call
  budget and deadline. Nothing is put in global settings.
- `anthropic` and `openai` are registered names that raise `ProviderUnavailableError`.

**Planned:** Anthropic, OpenAI and an OpenAI-compatible provider, with an accuracy run per provider.

**Before adding one:** `app/pipeline.py` records the provider name as "Google Gemini", error
messages mention Gemini, and the frontend's provider type allows only `gemini`.

## 6. Schema ingestion and embeddings (shipped, simpler than planned)

Full description, limits and known problems: **[ingestion.md](ingestion.md)**.

| Topic | Planned | Built | Why |
| --- | --- | --- | --- |
| Code | Reuse `ingest/schema_ingest.py` | Separate `app/connections/ingest.py`; shared `table_ddls()` and `embed_passage()` | Needs caps, a queue and two databases |
| Storage | `connection_id` on `schema_embeddings` | Separate `tenant_schema_embeddings` | Keeps the serving role off tenant data |
| When | Background job with an `indexing` state | The request reads the tables, a background job embeds them | Only the request has the credentials, so nothing that needs them can wait |
| Queue | Not specified | A PostgreSQL table with `SKIP LOCKED` and leases | No extra service, and the connection and its job are saved in one transaction |
| Table limit | For example 500 | 200 | Limits the cost per user |
| Drift | Hash the schema, re-embed only changes | Full rebuild on re-ingest, 24-hour expiry, and a hint after missing-table or missing-column errors | Simpler |
| Batching | Embed in batches | One table at a time | Not needed at this size |
| Contents | Primary keys and optional comments too | Columns, types, `NOT NULL` and foreign keys | Not built |

- Only structure is embedded and sent to the model, never rows. The connections dialog says the
  structure is stored and that schema text goes to the LLM.
- **Trade-off of a worker inside the app server:** embedding shares the CPU with questions. A separate
  worker service would fix that, at the cost of more to deploy.

## 7. CSV and PDF export (shipped in v0.7.0)

Both run in the browser. The PDF is generated without a library, instead of the jsPDF option first
considered. Decision and alternatives: section 17.

## 8. CSV / Excel upload (planned)

**Safety principles:** the LLM never writes. Writes use a separate credential and are explicit,
previewed, and confirmed.

**Flow:**
1. Ask for a separate writer credential. Today's role check rejects every role that can write, so
   uploads need their own check. Explain how to add a writer role.
2. Upload with a size limit (for example 10 MB) and row limit. Parse with `pandas` or the
   `csv` module for CSV and `openpyxl` for XLSX (`read_only=True`, `data_only=True`; ignore
   macros and external links).
3. Infer column types from a sample (integer, numeric, boolean, date/timestamp, text), fall
   back to text, and let the user override.
4. Sanitize identifiers: lowercase, replace non-alphanumerics, prefix if it starts with a
   digit, de-duplicate, and **always quote with `psycopg.sql.Identifier`**. Never build table
   or column names by string formatting.
5. Preview and confirm. Show the target table name, columns, types, and first rows.
6. Load in a single transaction with `COPY ... FROM STDIN` (psycopg `copy`), which is fast and
   parameter-safe. Roll back on any error and report the row number.
7. Create new tables only at first. Appending to existing tables requires matching types and an
   explicit confirmation, and comes later.
8. After success, re-introspect and re-embed the new table, so questions work immediately.

**Excel "merge" idea:** treat each sheet as its own table at first. Merging or joining sheets
is a later step, and can be done by letting the user ask questions across the uploaded tables.

## 9. Moving secrets out of plain env vars (shipped)

- `cloudbuild.yaml` mounts `DATABASE_URL`, `INGEST_DATABASE_URL`, `GEMINI_API_KEY` and `REDIS_URL`
  on Cloud Run from Secret Manager, with `--update-secrets`.
- The evaluation step reads `DATABASE_URL` and `GEMINI_API_KEY` through `availableSecrets`.
- The Cloud Build and Cloud Run service accounts need `secretmanager.secretAccessor`.
- The server Gemini key is used by the free tier as well as the deploy evaluation.

## 10. Control-plane grants (partly shipped)

**Shipped:** `schemadrill_readonly`, which runs model-generated SQL, has no access to `users`,
`user_datasets`, `tenant_connections` or `tenant_schema_embeddings`. The app reads and writes them
through the control-plane connection.

**Planned:**
- A `schemadrill_app` role for those tables. Today the control plane uses an owner role.
- A migration step. Today `tenant.py` runs the table scripts on first use and loads demo tables for
  each new user, so the control-plane role needs DDL rights.

## 11. Handling the Google and Neon identity split and session lifecycle (shipped in v0.2.0)

Google sign-in (Neon Auth on **your** project) and the user's own Neon account are unrelated
identities. Do not try to match them. The link is just rows in `tenant_connections` owned by your
`user_id` (the JWT `sub`). A user with several Google accounts has separate workspaces, which
is acceptable.

**Shipped design decisions for Google authentication:**
1. **Profile capture and conditional backfill from verified JWT claims.**
   - *Decision:* `current_user()` extracts `sub`, `email`, and `name`/`display_name` from the
     verified Neon Auth JWT (top-level or nested `user` claims). `provision_user()` inserts
     `(user_id, email, display_name)` with `ON CONFLICT (user_id) DO NOTHING RETURNING user_id`;
     only when no row is returned does it run an `UPDATE ... SET email = COALESCE(%s::text, email),
     display_name = COALESCE(%s::text, display_name) WHERE user_id = %s::text AND (email IS DISTINCT
     FROM COALESCE(%s::text, email) OR display_name IS DISTINCT FROM COALESCE(%s::text,
     display_name))`, and `GET /api/me` returns the stored `AuthenticatedUser`. Explicit `::text`
     casts are required because `psycopg` v3 binds `$N` parameters via PostgreSQL's server-side
     extended query protocol rather than client-side literal interpolation.
   - *Why:* Preserves exact `is_new_user` detection for one-time default dataset seeding,
     backfills existing `public.users` rows that predated profile capture, and avoids dead-tuple
     writes on unchanged subsequent requests.
   - *Alternatives considered:* Unconditional `INSERT ... ON CONFLICT DO UPDATE RETURNING`
     (rejected: `RETURNING` fires on every call, breaking `is_new_user` detection and writing a
     new heap tuple per request); separate Neon Auth server lookup (rejected: Better Auth's JWT
     plugin already embeds `session.user` claims in the signed token).
2. **Client 401 refresh-before-expire, cross-tab sign-out, and OAuth draft preservation.**
   - *Decision:* The SPA uses `@neondatabase/auth` with `BetterAuthReactAdapter()`. On an
     authenticated `401`, `api.ts` forces one fresh session/JWT fetch (`X-Force-Fetch: true`)
     and retries once before notifying session expiry. Active sessions also revalidate on window
     focus/`visibilitychange` and at `session.expiresAt`. Explicit sign-out broadcasts across
     tabs via `BroadcastChannel` (clearing UI state without raising an expiry warning) and clears
     draft state, whereas re-signing in after expiry stashes any draft `{question, dataset}` in
     `sessionStorage` across the full-page Google OAuth redirect.
   - *Why:* Neon Auth JWTs expire every 15 minutes while the Better Auth cookie session lasts
     longer; retrying once with a forced refresh absorbs clock skew and stale cached tokens
     transparently, while preserving typed SQL questions when a session genuinely expires.
   - *Alternatives considered:* Treating every `401` as immediate logout (rejected: interrupts
     users whose cookie session is still valid); storing drafts in `localStorage` (rejected:
     `sessionStorage` scopes drafts to the tab and clears cleanly on sign-out or tab close).

## 12. Cost and abuse (partly shipped)

| Control | Status |
| --- | --- |
| Free-tier hourly, daily and global limits, failing closed | Shipped |
| BYOK, key-validation and connection-change rate limits | Shipped |
| Connections per user (3), tables per connection (200) | Shipped |
| Query deadline, provider call cap, concurrency caps | Shipped |
| Cloud Run `min=0` with a maximum instance count | Set when deploying by hand (README). `cloudbuild.yaml` doesn't set it |
| Rate limit on `inspect` | Not built |
| Upload size limits, usage metering | Planned |

BYOK moves LLM cost to the user. The remaining costs are the free tier, Cloud Run, the control-plane
database and embedding CPU time. Set a billing alert.

## 13. CI static analysis: CodeQL Advanced Setup vs Default Setup (shipped in v0.2.2)

- **Decision:** Replace GitHub's dynamic CodeQL Default Setup with a committed
  `.github/workflows/codeql.yml` workflow pinned to `github/codeql-action@v4.39.1`, scanning
  `actions`, `javascript-typescript`, and `python` with `workflow_dispatch` enabled.
- **Why:** Floating `github/codeql-action@v4` (`v4.39.2`) deleted the runner's pre-cached
  `/opt/hostedtoolcache/CodeQL/2.27.3` bundle and repeatedly failed with `HTTP 504` downloading
  `codeql-bundle-v2.27.4` from GitHub Releases, while `on: dynamic` hid **Re-run jobs** in the
  UI. Pinning `v4.39.1` uses the pre-cached `2.27.3` bundle off local disk with zero download,
  restores manual reruns, and extends coverage to the React/TypeScript frontend and Actions YAML.
- **Alternatives considered:** Keeping Default Setup and pushing empty commits until GitHub's
  `2.27.4` CDN recovered (rejected: flaky, unrepeatable, and Python-only); scanning Python only
  in `codeql.yml` (rejected: misses `frontend/src` and `.github/workflows`).

## 14. Per-request retrieval & retry tuning parameters (shipped in v0.4.0)

- **Decision:** Expose optional bounded tuning parameters on `QueryRequest` (`top_k: int = 6`
  with `1 <= top_k <= 10`, `fk_expansion: bool = False`, and `max_retries: int = 1` with
  `0 <= max_retries <= 3`) and surface them in the authenticated frontend UI (`top_k` dropdown
  `1..10` with tradeoff tooltip, `max_retries` dropdown `0..3`, and `fk_expansion` switch).
  In `POST /query`, these map to a request-scoped `Settings` copy (`model_copy(update=...)`)
  where `effective_attempt_budget = 1 + payload.max_retries` and `disable_self_correction =
  (payload.max_retries == 0)`. The whole request is bounded by `QUERY_DEADLINE_SECONDS`. On the free
  tier, `max_retries` is first capped at `FREE_TIER_MAX_RETRIES`.
- **Why:** Users querying simple tables can trade down to `top_k=1..2`, `fk_expansion=false`, and
  `max_retries=0` for lower latency and token usage, while complex multi-table analytical queries
  can opt into higher `top_k`, one-hop FK expansion, and up to 3 self-correction retries.
  `Settings.max_retries` historically represents the total attempt budget in `run_pipeline()`
  and `evaluation/`, so translating `QueryRequest.max_retries` into `1 + payload.max_retries`
  at the HTTP boundary gives API consumers standard retry-count semantics (`0` = no retries,
  matching `execution_trace.retry_count`) without breaking existing pipeline or evaluation
  contracts.
- **Alternatives considered:** Renaming `Settings.max_retries` across `app/` and `evaluation/`
  (rejected: unnecessary churn across tests and benchmark configs); allowing unbounded `top_k` or
  `max_retries` in `QueryRequest` (rejected: risks token/latency abuse).

## 15. Redis hosting & CI/CD strategy: Upstash on Cloud Run, no remote Redis in GitHub Actions (shipped in v0.4.1)

- **Decision:**
  - **Production (Cloud Run, `asia-south1`):** Host Redis on **Upstash Redis** (serverless,
    free tier, TLS `rediss://...`), store the connection string in GCP Secret Manager as
    `schemadrill-redis-url`, and mount it declaratively via `--update-secrets` in
    [cloudbuild.yaml](../cloudbuild.yaml).
  - **GitHub Actions CI:** Do **not** configure `REDIS_URL` or connect to Upstash/external
    Redis in `.github/workflows/ci.yml`. Unit tests in `quality` exercise `RedisRateLimiter`
    with `FakeRedis`, and `docker-postgres` brings up the isolated `redis:7-alpine` container
    from `docker-compose.yml` during `docker compose up -d app`.
  - **Local development:** `docker compose up` runs `redis:7-alpine` with
    `REDIS_URL=redis://redis:6379/0` and zero external secrets; bare local runs without
    `REDIS_URL` fall back cleanly to `InMemoryRateLimiter`.
- **Why:**
  - Upstash scales to zero on a free tier and connects over public TLS (`rediss://`) without
    requiring a Serverless VPC Access connector, whereas GCP Memorystore starts around
    \$36/month and requires VPC egress configuration.
  - Because SchemaDrill's backend is Python/FastAPI (`redis.asyncio.from_url(settings.redis_url)`),
    it uses the standard `rediss://` TCP/TLS URL directly rather than `@upstash/redis` or
    `UPSTASH_REDIS_REST_*` JS/REST clients (the Vite React frontend is a static browser SPA and
    must never hold Redis credentials).
  - Keeping Upstash out of GitHub Actions avoids external network flakiness, unnecessary
    latency, and cross-PR rate-limit key collisions.
- **Alternatives considered:** GCP Memorystore (rejected: fixed monthly cost + VPC connector);
  connecting GitHub Actions to Upstash via a repository secret (rejected: shared mutable state
  across concurrent CI runs); `@upstash/redis` JS client (rejected: backend is Python/FastAPI).

## 16. Phase 1 BYOK: browser-held keys, tiering, and model fallback (shipped in v0.5.0)

- **Decision:** Implement Phase 1 BYOK with browser-held keys (ephemeral JavaScript module memory only for secrets, with non-sensitive model preferences in `sessionStorage` to mitigate CWE-312 cleartext storage alerts), per-request `SecretStr` transport via `X-LLM-Api-Key` / `X-LLM-Provider` headers, an `LLMProvider` abstraction (`app/providers/`), strict free-tier vs BYOK rate-limiting, `POST /api/llm/validate` with HMAC-SHA256 fingerprinted model caching, `invalid_key` (`403 invalid_llm_key`) vs `401` session-expiry separation, and sticky model fallback under a monotonic `QUERY_DEADLINE_SECONDS` and `MAX_TOTAL_PROVIDER_CALLS` cap.
- **Why:** Users can bring their own Gemini quota and pick models immediately without requiring KMS, encrypted DB columns, or key custody on the server, while the server's free-tier key stays protected by fail-closed hourly/daily/global caps and an in-memory fallback limiter when Redis is unset. Ephemeral closure memory prevents client-side secrets from being exposed to web storage extraction (CWE-312 / CWE-315 / CWE-359).
- **Security statement:** Keys are never stored on the server, are redacted from logs, are never persisted to browser web storage (`sessionStorage` / `localStorage`), and are never placed in `RetryState`, `InternalTrace`, or public traces; they transit server memory per request only.
- **Difference from database credentials:** this applies to LLM keys only. Connection strings are kept in `sessionStorage` (section 1).

## 17. Client-side PDF 1.4 export and CSV formula-injection hardening (shipped in v0.7.0)

- **Decision:**
  - **Zero-dependency client-side PDF 1.4 generator (`frontend/src/utils/export.ts`):** Generate standards-compliant multi-page PDF 1.4 documents (`%PDF-1.4`, Type1 `Helvetica` / `Helvetica-Bold` / `Courier` with `WinAnsiEncoding`) directly in the browser without third-party PDF libraries or backend CPU endpoints. Each report includes a branded header banner, dataset/row/column/attempt/timestamp metadata, wrapped natural-language question, user-selected query options (`top_k`, `fk_expansion`, `max_retries`, tier, model) + the full expanded Execution Trace ("Show details" per-stage breakdown: exact `ms` durations, retrieved tables, LLM provider/model, AST/syntax/EXPLAIN check statuses, retry categories, and execution mode), `Courier` SQL block, and a paginated result table (auto-switching A4 portrait vs landscape for `> 5` columns, repeating table headers across page breaks, and capping at `PDF_MAX_ROWS = 500` with an explicit truncation notice).
  - **CSV formula-injection protection (`sanitizeCsvCell`):** Prefix cells starting with `=`, `+`, `-`, `@`, `\t`, or `\r` with a leading single quote (`'`) before RFC 4180 double-quote escaping.
- **Why:**
  - Client-side PDF generation keeps Cloud Run CPU, memory, and container image size unchanged while avoiding third-party npm supply-chain/audit churn (`jspdf` / `html2canvas`).
  - Prefixing formula-trigger characters prevents spreadsheet execution (CWE-1236) when users open exported query results in Excel or Google Sheets.
- **Alternatives considered:** Server-side ReportLab/WeasyPrint endpoint (rejected: adds backend dependencies, increases Cloud Run CPU/egress, and requires re-sending or caching result rows on the server); `jspdf` + `jspdf-autotable` npm packages (rejected: adds external bundle weight and transitive dependency surface for a layout that standard PDF 1.4 Type1 primitives handle cleanly in ~300 lines of TypeScript).

## 18. Dark-theme form controls, fluid responsive layout, and brand assets (shipped in v0.7.1–v0.7.2)

- **Decision:** Enforce `color-scheme: dark` on `:root`, style all `<select>`, `<option>`, `<optgroup>`, `<input>`, and `ConnectionsModal` elements (`.guide-toggle-btn`, `.btn-primary`, `.btn-secondary`, `.btn-danger`, `.connection-item`), widen `.app-shell` with fluid `clamp()` sizing and a `960px` two-column-to-single-column workspace breakpoint in [styles.css](../frontend/src/styles.css), and serve static brand assets (`logo-mark.jpg`, `logo-banner.jpg`, multi-resolution `favicon.ico`, `favicon-32x32.png`, `favicon-16x16.png`, and `apple-touch-icon.png`) from `frontend/public/` alongside OpenGraph/Twitter preview metadata in `frontend/index.html`.
- **Why:** Explicit dark-mode CSS and `color-scheme: dark` eliminate white native browser buttons, `<select>` option popups, and text/password inputs on dark surfaces, while fluid `clamp()` sizing and a `960px` breakpoint prevent horizontal overflow and cramped multi-column panels across desktop, tablet, and mobile viewports. Dedicated tightly-cropped `.ico` and PNG tab icons ensure crisp browser tab rendering at `16px`/`32px` without loading uncropped megapixel images.

## 19. Balanced query relevance & clarity gate (shipped in v0.7.3)

- **Decision:** Extend `SqlResponse` in [app/models.py](../app/models.py) with `intent: Literal["read", "change", "irrelevant", "needs_detail"]` and `message: str | None`, instruct `SYSTEM_PROMPT` / `USER_DB_SYSTEM_PROMPT` in [app/prompting.py](../app/prompting.py) to remain permissive on short/broad valid database questions (`"list artists"`, `"top 5 tracks"`) while flagging off-topic chat (`irrelevant`) or unintelligible fragments (`needs_detail`), and backstop it in [app/pipeline.py](../app/pipeline.py) with deterministic pre-LLM punctuation filtering and a table-less string-literal reply guard (`_is_tableless_literal_reply`).
- **Why:** Without an explicit non-SQL outcome, LLMs forced to emit SQL turn off-topic prompts into `SELECT 'I am an AI...'` or hallucinate `LIKE '%...%'` filters on gibberish. Pairing prompt-level guidance with deterministic table-less literal detection stops junk execution while preserving zero-friction UX on short valid queries and showing an amber `.warning-state` card with available table names in [App.jsx](../frontend/src/App.jsx).
