# Architecture

The parts, how they talk to each other, and what is stored. For the functions, see the [code tour](code-tour.md). For the reasons,
see [decisions](decisions.md).

## The whole system

```mermaid
flowchart LR
    User([User browser])
    subgraph CR["Google Cloud Run (asia-south1)"]
        FE["React/Vite SPA<br/>(static, served by FastAPI)"]
        API["FastAPI app"]
        W["Ingestion worker<br/>one thread per server"]
        EMB["Embedding model<br/>BAAI/bge-small-en-v1.5<br/>(preloaded, CPU)"]
    end
    NAuth["Neon Auth<br/>(Managed Better Auth + Google OAuth)"]
    NPG[("SchemaDrill's Postgres + pgvector<br/>users, connections, job queue,<br/>table definitions, demo data")]
    UDB[("User's Neon database<br/>read-only role")]
    Redis[("Redis<br/>rate limiting")]
    Gemini["Gemini API<br/>(server key or the user's key)"]

    User -->|HTML/JS| FE
    User -->|Sign in with Google| NAuth
    NAuth -->|JWT| User
    User -->|"Bearer JWT, optional X-LLM-Api-Key and X-DB-Url"| API
    API -->|"JWKS fetch / verify JWT"| NAuth
    API --> EMB
    API -->|wakes| W
    W --> EMB
    W -->|"claims jobs, saves embeddings"| NPG
    API -->|"users, connections, new jobs,<br/>vector search, demo queries"| NPG
    API -->|"reads table definitions,<br/>EXPLAIN, SELECT"| UDB
    API -->|"counts requests"| Redis
    API -->|"structured SQL generation"| Gemini
```

Each server has its own API, embedding model and worker. Without `REDIS_URL`, each one also counts requests in its own memory.

## One question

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
    A->>R: limit on all requests
    A->>T: provision_user (idempotent)
    A->>T: user_has_dataset, or load and check the user's connection
    A->>R: free tier: hour, day, global buckets. Own key: per-minute bucket
    A->>A: concurrency semaphores (fast-fail 503)
    A->>P: run_pipeline in a worker thread, with a deadline
    P->>V: every table if small, else embed question, top-k DDL (+ optional FK hop), once
    loop attempts = 1 + max_retries (stateless retry)
        P->>G: system + question + DDL (+ last SQL and feedback)
        G-->>P: SqlResponse (Instructor-validated)
        P->>S: parse, SELECT-only, table scope, function denylist, LIMIT
        P->>D: EXPLAIN (dry run)
        P->>D: execute in a read-only transaction, fetch max_rows+1
    end
    P-->>A: QueryResult
    A-->>B: SQL + rows + execution trace
```

A request to change data on your own database returns a script. It is never planned or run.

## Connecting a database

The request reads the table definitions and saves a job. The worker does the rest.

```mermaid
flowchart LR
    REQ["Connect or re-ingest"] --> CHK["Check URL, host, role"] --> D["Read the tables<br/>from the user's database"]
    D --> J[("Connection and job,<br/>saved together")] --> W["Worker embeds<br/>each table"] --> E[("Embeddings,<br/>saved all at once")]
```

The connection string is only used in the first three boxes. The steps in order, leases and retries are in
[ingestion](ingestion.md). Demo tables are embedded by hand, with `python -m ingest.schema_ingest`.

## From a push to the live site

```mermaid
flowchart TD
    Push[git push main] --> GHA["GitHub Actions<br/>lint, tests, frontend build and audit,<br/>tests on real Postgres"]
    Push --> B1["Cloud Build<br/>docker build"]
    B1 --> B2["Tests inside the image"]
    B2 --> B4["5 Chinook questions to Gemini"]
    B4 -->|all right| B5["Push the image, deploy to Cloud Run"]
    B4 -->|one wrong| Stop([No deploy])
```

The two run side by side, so a failed GitHub check doesn't stop a deploy. A deploy doesn't change the database.

## What is stored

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

No table has a column for a database password or a Gemini key. `schema_embeddings` describes the demo data.

## Who may read what

| Login | Used for | Can read users and connections |
| --- | --- | --- |
| `schemadrill_readonly` (`DATABASE_URL`) | The model's SQL and the table search, on demo data | No |
| Owner (`INGEST_DATABASE_URL`) | Users, connections, jobs, and the table search on user databases | Yes |
| The user's own read-only role | Everything on the user's database | It's another database |
