# SchemaDrill Architecture

Status as of 2026-11-29 (v0.8.0). This describes the code in the repository; section 9 lists what is planned.

| For | See |
| --- | --- |
| Ingestion and embeddings in detail | [ingestion.md](ingestion.md) |
| Endpoints and errors | [api-reference.md](api-reference.md) |
| Settings | [configuration.md](configuration.md) |
| Module by module | [modules.md](modules.md) |
| Design rationale | [solution-design.md](solution-design.md) |
| Planned work, and history | [roadmap.md](roadmap.md), [changelog.md](changelog.md) |

## 1. System context (shipped)

```mermaid
flowchart LR
    User([User browser])
    subgraph CR["Google Cloud Run (asia-south1)"]
        FE["React/Vite SPA<br/>(static, served by FastAPI)"]
        API["FastAPI app<br/>app/main.py, app/api, app/services"]
        EMB["Embedding model<br/>BAAI/bge-small-en-v1.5<br/>(preloaded, CPU)"]
    end
    NAuth["Neon Auth<br/>(Managed Better Auth + Google OAuth)"]
    NPG[("Neon Postgres + pgvector<br/>users, connections, embeddings,<br/>demo schemas")]
    UDB[("User's Neon database<br/>read-only role")]
    Redis[("Redis<br/>rate limiting")]
    Gemini["Gemini API<br/>(server key or the user's key)"]

    User -->|HTML/JS| FE
    User -->|Sign in with Google| NAuth
    NAuth -->|JWT| User
    User -->|"Bearer JWT, optional X-LLM-Api-Key and X-DB-Url"| API
    API -->|"JWKS fetch / verify JWT"| NAuth
    API --> EMB
    API -->|"users, connections, embeddings,<br/>vector search, EXPLAIN, SELECT"| NPG
    API -->|"schema ingestion, EXPLAIN, SELECT"| UDB
    API -->|"check()"| Redis
    API -->|"structured SQL generation"| Gemini
```

Without `REDIS_URL`, rate limits use an in-process limiter.

## 2. Request lifecycle (shipped)

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant A as FastAPI /query
    participant Au as auth.current_user
    participant T as tenant / connections
    participant R as Rate limiter
    participant P as pipeline
    participant V as pgvector retrieval
    participant G as Gemini
    participant S as sql_guard
    participant D as Demo DB or user DB

    B->>A: POST /query {db, question, top_k?, fk_expansion?, max_retries?, connection_id?}
    A->>Au: verify JWT (JWKS, issuer, optional audience)
    Au-->>A: user (sub)
    A->>T: provision_user (idempotent)
    A->>T: user_has_dataset, or load and check the user's connection
    A->>R: free tier: hour, day, global buckets. BYOK: per-minute bucket
    A->>A: concurrency semaphores (fast-fail 503)
    A->>P: run_pipeline in a worker thread, with a deadline
    P->>V: embed question, top-k DDL (+ optional FK hop), once
    loop attempts = 1 + max_retries (stateless retry)
        P->>G: system + question + DDL (+ last SQL and feedback)
        G-->>P: SqlResponse (Instructor-validated)
        P->>S: parse, SELECT-only, table scope, function denylist, LIMIT
        P->>D: EXPLAIN (dry run)
    end
    P->>D: execute in a read-only transaction, fetch max_rows+1
    P-->>A: QueryResult
    A-->>B: SQL + rows + execution trace
```

On a user database, a change request returns a script that is never explained or executed.
A question with fewer than two letters or digits is rejected before retrieval. The question is
embedded on every request and its vector isn't stored with the table embeddings.

## 3. Pipeline stages (shipped)

```mermaid
flowchart LR
    RS[("RetryState<br/>question, retrieved_ddl,<br/>attempt, last_sql, last_error")]
    R["retrieve<br/>once per run"] --> G[generate] --> Gate["gate<br/>guard_sql + EXPLAIN"] --> E["execute<br/>row and byte caps"]
    Gate -- "parse_error / sql_guard / dry_run_error" --> G
    E -- "row_cap" --> G
    E -- "db error" --> Fail([terminal error])
    G -- "irrelevant / needs_detail" --> Fail
    E --> OK([QueryResult])
    RS -.validated at every boundary.- R
```

On a demo dataset, a change statement or a table-less text reply also ends the request without a retry.

## 4. Ingestion (shipped)

Table embeddings are created here, not while answering questions.

```mermaid
flowchart LR
    subgraph Demo["Demo schemas: run by hand or in CI"]
        CLI["python -m ingest.schema_ingest SCHEMA"] --> D1["table_ddls()"] --> E1["embed_passage()"] --> SE[("schema_embeddings")]
    end
    subgraph User["User databases: during the API request, then in the background"]
        REQ["POST /api/connections<br/>or reingest"] --> CHK["validate URL, host, role"] --> D2["table_ddls()<br/>from the user's DB"] --> J[("ingest_jobs<br/>in SchemaDrill's DB")] --> E2["worker:<br/>embed_passage()"] --> TSE[("tenant_schema_embeddings<br/>in SchemaDrill's DB")]
    end
```

The connection string is used only during the request. Rows for a user connection are committed
together at the end. Schema changes are not detected
automatically. Limits, failure behaviour and known problems: [ingestion.md](ingestion.md).

## 5. Deployment and CI/CD (shipped)

```mermaid
flowchart TD
    Push[git push main] --> GHA["GitHub Actions<br/>ruff, black, pytest,<br/>frontend build + audit,<br/>docker/pgvector smoke,<br/>foreign-key check as SELECT-only role,<br/>gold-as-generated eval = 1.0"]
    Push --> CB["Cloud Build trigger<br/>cloudbuild.yaml"]
    CB --> B1[docker build<br/>PyPI fallback for torch]
    B1 --> B2["pytest inside image"]
    B2 --> B4["Live Gemini Chinook eval (Secret Manager)<br/>must be 100% result-set + execution success"]
    B4 -->|pass| B5[docker push to Artifact Registry]
    B5 --> B6[gcloud run deploy schemadrill]
    B4 -->|fail| Stop([Deploy blocked])
```

The two pipelines are independent: Cloud Build doesn't wait for GitHub Actions. Deployment doesn't
run ingestion or SQL migrations.

## 6. Data model (shipped)

```mermaid
erDiagram
    users ||--o{ user_datasets : owns
    users ||--o{ tenant_connections : owns
    tenant_connections ||--o{ tenant_schema_embeddings : has
    tenant_connections ||--o{ ingest_jobs : "ingested by"
    users {
        text user_id PK "Neon Auth JWT sub"
        text email
        text display_name
        timestamptz created_at
    }
    user_datasets {
        text dataset_id PK
        text user_id PK
        text label
        text schema_name
        timestamptz created_at
    }
    schema_embeddings {
        text schema_name PK
        text table_name PK
        text ddl_text
        vector embedding "384 dims, HNSW cosine"
    }
    tenant_connections {
        uuid id PK
        text user_id FK
        text label
        text host
        text database
        text role_name
        text_array schemas
        text idempotency_key "unique per user, may be null"
        text ingest_status "running, ready, failed"
        int table_count
        timestamptz ingested_at
        timestamptz expires_at
        timestamptz created_at
    }
    tenant_schema_embeddings {
        uuid connection_id PK
        text schema_name PK
        text table_name PK
        text user_id
        text ddl
        vector embedding "384 dims, exact scan"
    }
    ingest_jobs {
        uuid id PK
        uuid connection_id FK
        text user_id
        text status "queued, running, succeeded, failed"
        jsonb definitions "cleared when the job ends"
        int tables_total
        int tables_done
        int attempts
        timestamptz run_after
        uuid lease_token
        timestamptz lease_expires_at
        text error_code
        timestamptz created_at
        timestamptz finished_at
    }
```

No table stores a database password or an LLM key. `schema_embeddings` describes the demo schemas.

Database access uses two connections. The serving role (`schemadrill_readonly`) runs demo
retrieval and model-generated SQL, and has no access to user or connection tables. The
control-plane connection reads and writes those tables.

## 7. Architectural decisions (ADR log)

| # | Decision | Why | Trade-off / consequence |
| --- | --- | --- | --- |
| 1 | **FastAPI + Pydantic contracts** at every boundary | Typed, testable, OpenAPI for free | Some validation overhead |
| 2 | **pgvector in the same Postgres** for schema retrieval (behind a `RetrievalProvider` protocol) | One datastore, no extra infra. HNSW cosine is enough for table-level DDL | pgvector is the only backend; another needs a new `RetrievalProvider` implementation |
| 3 | **Retrieve table DDL, not full schema**; optional one-hop FK expansion and a full-schema baseline | Cuts prompt tokens and is ablatable | FK expansion off by default; recall depends on `top_k` (default 6) |
| 4 | **Stateless retry** (`RetryState` rebuilds the prompt each attempt, keeps only latest SQL/error) | The original loop accumulated messages, so token cost grew per retry | Model does not see older failures |
| 5 | **Pipeline as `RetryState -> RetryState` stages**, validated each boundary | Isolated, testable stages; retrieval fixed across retries | Run-level DataFrame lives in a side context |
| 6 | **Deterministic AST SQL guard** (sqlglot) before `EXPLAIN` | No LLM in the security path. Rejects non-SELECT, multi-statement, nested mutation/DDL/locking/command AST nodes (such as data-modifying CTEs, `SELECT ... INTO`, `FOR UPDATE`), out-of-scope tables, dangerous functions (including `set_config`), unbounded LIMIT | Generic error messages hide restricted names |
| 7 | **Defense in depth for DB access**: full-AST guard + `EXPLAIN` dry-run + `SET TRANSACTION READ ONLY` + `SELECT`-only serving role + row cap (`max+1`) | A single bypass should not mean data loss; future write support will remain gated behind explicit user confirmation | Serving deployments using `schemadrill_readonly` must configure `INGEST_DATABASE_URL` for `provision_user()` writes |
| 8 | **Result-set accuracy as the primary metric**, AST similarity diagnostic only | AST/"executed OK" misreport correctness. Multiset comparison keeps duplicates | Must be validated against the official BIRD/Spider scorer before publishing numbers |
| 9 | **One `evaluation/` package.** The earlier `eval/` package was merged into it | Fast deterministic Chinook CI and opt-in BIRD share one evaluator | Commands moved: `eval.run_benchmark` is now `evaluation.live` |
| 10 | **Gold-as-generated CI smoke** + live Gemini gate at deploy | PR CI needs no secrets. Deploy is gated on real model quality | Deploy gate depends on live Gemini availability |
| 11 | **Redis rate limit + in-process concurrency semaphore + provider backoff**, configurable fail-open | Protects Gemini quota and capacity across Cloud Run instances | Redis becomes a runtime dependency |
| 12 | **Single container**: Vite build served by FastAPI `StaticFiles` | One deploy artifact, no CORS | Frontend and API scale together |
| 13 | **Preload embedding model at startup** (default) | Predictable first-query latency | Slower cold start; 2Gi memory |
| 14 | **Offline wheel cache locally, PyPI fallback in Cloud Build** | Local/GHA builds hit broken torch downloads. Cloud Build must not upload 331 MB | Two install paths in the Dockerfile |
| 15 | **Neon Auth (Managed Better Auth, Google provider) with backend JWKS verification** (EdDSA/RS256, issuer and optional audience) | No custom auth server. Stateless, works on scale-to-zero | Issuer needs origin normalization (`fb62b1d`) |
| 16 | **Tenant keyed on JWT `sub`**; lazy idempotent `provision_user` seeds default datasets | No signup webhook needed | First request pays the provisioning cost |
| 17 | **Split provisioning URL**: admin URL used when the serving URL is the read-only role | Read-only role cannot create schemas | Two credentials in config |
| 18 | **Cloud Run Source/Artifact Registry deploy, `min=0`**, Cloud Logging only | Low-cost demo | Cold starts |
| 19 | **Committed CodeQL Advanced Setup (`codeql.yml`) pinned to `v4.39.1`** (`actions`, `javascript-typescript`, `python`) | GitHub Default Setup (`dynamic`, `@v4`) deleted pre-cached `2.27.3`, hit `504` downloading `2.27.4`, and disabled UI reruns | Requires Default Setup disabled in repo settings; bump pinned tag periodically |
| 20 | **Per-request bounded tuning parameters on `POST /query`** (`top_k` 1–10, `fk_expansion`, `max_retries` 0–3) mapped to a request-scoped `Settings` copy | Lets authenticated UI and API callers choose latency vs recall/recovery without mutating global config or changing `run_pipeline` contracts | `QueryRequest.max_retries` (0–3 retries) maps to `1 + max_retries` total attempts in `run_pipeline` |
| 21 | **Upstash Redis (`rediss://`) via Secret Manager in Cloud Run; no remote Redis in GitHub Actions or local `.env` required** | Upstash scales to zero on a free tier over public TLS without a VPC connector; local Compose uses `redis:7-alpine` and CI uses `FakeRedis` + Compose | Requires `schemadrill-redis-url` secret in GCP Secret Manager before Cloud Build deploys |
| 22 | **Browser memory-only secret isolation for BYOK (`apiKey` in JS module closure, non-sensitive preferences in `sessionStorage`)** | Mitigates CodeQL CWE-312 (`js/clear-text-storage-of-sensitive-data`) and prevents XSS web storage exfiltration of user LLM keys | Re-entering API key required after a full browser tab reload. Database connection strings are not covered: they are kept in `sessionStorage` |
| 23 | **Zero-dependency client-side PDF 1.4 export & CSV formula-injection guard (`frontend/src/utils/export.ts`)** | Produces multi-page PDF reports (question, SQL, metadata, paginated table up to 500 rows, auto portrait/landscape) and CWE-1236-safe CSV files in the browser with zero server CPU/egress or npm supply-chain risk | PDF uses standard Type1 `WinAnsiEncoding` fonts (`Helvetica`, `Courier`) and caps at 500 rows (full rows via CSV) |
| 24 | **User-database ingestion runs in a background worker**, fed by a job queue in PostgreSQL. The request only reads the table definitions. Embeddings go into a separate `tenant_schema_embeddings` table | Only the request has the credentials, so it does the one step that needs them. A restart doesn't lose the job. A separate table keeps the serving role off tenant data | Embedding shares the CPU with questions, and Cloud Run must keep the CPU on after a response. Limit of 200 tables. Re-ingest rebuilds everything |
| 25 | **Optional `Idempotency-Key` on `POST /api/connections`**, stored on the connection row | A lost answer no longer leads to a duplicate connection. The key and the connection are saved together, so no separate store is needed | Only this endpoint has it. Reloading the page or changing the label starts a new attempt |

## 8. Known gaps and risks (honest list)

- **Demo isolation is by dataset ACL, not data isolation.** All users share the same physical `chinook`, `ecommerce`, and other schemas. `user_datasets` only controls who may query which `schema_name`. That is acceptable for read-only demo data. User-owned data is queried on the user's own database.
- The control-plane connection is an owner or writer role until a dedicated role (`schemadrill_app`) exists.
- The SQL guard blocks functions by name (a denylist). Database privileges are the stronger boundary.
- Demo queries have no statement timeout in the application code.
- An expired connection can't be re-ingested once it has been cleaned up. See [ingestion.md](ingestion.md#known-problems).
- Demo schemas have no embeddings until each is ingested by hand. Rows for dropped demo tables are never removed.
- Embeddings don't record which model produced them.
- Leaving the Neon Auth issuer or audience unset skips that JWT check.
- Logs include demo questions, and table names and similarity scores for demo and user databases.
- The database-permission test fails whenever a database is reachable, so in practice it only checks the SQL text.
- With the default `top_k` of 6, every table in each ingested demo dataset (at most 6) is retrieved and authorized.
- The read-only check on user databases runs at inspect, ingest and re-ingest, not on each query, and does not cover every privilege.
- The browser keeps database connection strings in `sessionStorage`. The LLM key is held in memory only.
- Rate-limit fallback, concurrency limits and the model-list cache are per instance.
- Duplicate commits from a rebase (e.g. `c88289a`/`a3870bc`) exist in history. Cosmetic only.

## 9. Planned (not implemented)

See [roadmap.md](roadmap.md).

- Providers other than Gemini, behind the existing `LLMProvider` interface.
- CSV / Excel upload, using a separate writer credential.
- A dedicated control-plane writer role, and schema migrations outside the request path.
- Query history and usage metering.

Storing connection strings or LLM keys on the server, with KMS encryption, was an earlier plan.
The shipped design stores neither.
