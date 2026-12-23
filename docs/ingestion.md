# Schema Ingestion and Embeddings

How table definitions become embeddings, when that happens, where they are stored, and how they
are used at query time. Checked against the code at v0.8.0.

## In short

- A table embedding is created when a schema is **ingested**, never when a question is asked.
- One embedding is made per table, from that table's generated DDL text. **Table rows are never
  embedded.**
- There are two independent paths with separate storage:

| | Demo schemas | User-connected databases |
| --- | --- | --- |
| Code | `ingest/schema_ingest.py` | `app/connections/ingest.py`, called by `app/connections/service.py` |
| Trigger | Someone runs the CLI | `POST /api/connections` or `POST /api/connections/{id}/reingest` |
| Runs in | A manual command (also CI) | The API request, in a worker thread. The client waits |
| Stored in | `public.schema_embeddings` | `public.tenant_schema_embeddings` |
| Key | `(schema_name, table_name)` | `(connection_id, schema_name, table_name)` |
| Vector search | HNSW cosine index | Exact cosine scan of one connection's schema |
| Written with | `INGEST_DATABASE_URL` | `Settings.control_plane_database_url` |
| Tables read | Base tables in the schema | Ordinary and partitioned tables the role can `SELECT` |
| Lifetime | Until overwritten or deleted by hand | Until disconnect or expiry (24 hours by default) |

The user's database is only ever read. Embeddings for user databases are written to SchemaDrill's
own database.

## What gets embedded

`table_ddls()` in `app/schema.py` builds the text for all of a schema's tables in three queries, however
many tables there are. Example for the Chinook `track` table:

```sql
CREATE TABLE chinook.track (
  track_id integer NOT NULL,
  name text NOT NULL,
  album_id integer NOT NULL,
  milliseconds integer NOT NULL,
  unit_price numeric NOT NULL,
  FOREIGN KEY (album_id) REFERENCES album(album_id)
);
```

| Included | Not included |
| --- | --- |
| Schema and table name | Primary keys, unique and check constraints |
| Column names, types and `NOT NULL`, in column order | Defaults, precision and scale, column comments |
| Foreign keys, including multi-column keys | Indexes, row counts, sample values |

Foreign keys come from `pg_catalog.pg_constraint`, because `information_schema` hides them from
roles that only have `SELECT`. A foreign key is left out when the role can't read the referenced
table. The referenced table name is not schema-qualified.

Names are quoted only where PostgreSQL needs it, such as `"createdAt"` or `"order"`, so the model can
copy them as they are.

## The embedding model

`app/embedding.py` loads the sentence-transformers model named by `EMBEDDING_MODEL` (default
`BAAI/bge-small-en-v1.5`) once per process and runs it locally.

| Function | Used for | Input |
| --- | --- | --- |
| `embed_passage()` | Ingestion | The DDL text, unchanged |
| `embed_query()` | Each question | `Represent this question for searching relevant database schema: ` plus the question |

Both return normalized vectors. Both tables declare `vector(384)`, so a model with another
dimension needs a schema change, and **any** model change needs every schema re-ingested. Nothing
checks that stored vectors came from the current model.

`PRELOAD_EMBEDDING_MODEL=true` (default) loads the model at application startup.

## Path 1: demo schemas

```sh
python -m ingest.schema_ingest chinook
```

1. Connects to `INGEST_DATABASE_URL` directly (it does not use `control_plane_database_url`).
2. Lists base tables in the schema.
3. Builds the DDL, embeds it, and upserts one row per table. Each row commits on its own.

Things to know:

- **Each schema must be ingested separately.** Creating a user loads the tables for `chinook`,
  `ecommerce`, `organization` and `complex_synthetic`, but does not create embeddings. Until a
  schema is ingested, retrieval for it returns no tables, so the guard authorizes none and its
  queries fail.
- **Rows for dropped tables are not removed.** The command only inserts and updates. Delete them
  by hand.
- Run it again after any change to a demo schema.

## Path 2: user-connected databases

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant A as FastAPI
    participant S as connections/service
    participant U as User's Neon DB
    participant C as Control-plane DB

    B->>A: POST /api/connections (X-DB-Url, label, schemas)
    A->>A: verify JWT, rate limit, validate the URL and host
    A->>S: create_and_ingest_connection (worker thread)
    S->>C: delete expired connections, mark stale runs failed
    S->>C: lock this user, check connection limit, INSERT status 'running', COMMIT
    S->>U: connect (TLS, read-only transaction), verify role
    loop each selected schema
        S->>U: list readable tables, then read all their columns and foreign keys
    end
    S->>U: end the transaction, so slow embedding can't hit its idle timeout
    loop each table
        S->>S: embed_passage()
        S->>C: upsert row (not committed yet)
    end
    S->>C: UPDATE status 'ready', COMMIT with all rows
    A-->>B: connection summary
```

`POST /api/connections/inspect` is a separate, earlier step. It lists schemas and stores nothing.
Its table counts include views and materialized views, which ingestion skips, so the ingested
count can be lower.

### Re-ingest

`reingest_connection()` requires the host, database and role in the new string to match the
stored connection, otherwise it returns `connection_mismatch`. It deletes the connection's old
rows and inserts new ones in **one transaction**, using the schemas chosen when the connection was
created. Success resets the expiry.

### States

| `ingest_status` | Meaning | Can be queried |
| --- | --- | --- |
| `running` | Ingestion in progress | No (`409 connection_not_ready`) |
| `ready` | All rows committed | Yes, until it expires (`409 schema_stale` after) |
| `failed` | Ingestion failed or was marked stale | No (`409 connection_not_ready`) |

### When ingestion fails

| | New connection | Re-ingest |
| --- | --- | --- |
| Embedding rows | None remain | The old rows remain, because the delete is rolled back |
| Status | `failed` | `failed` |
| Queryable | No | No, until a re-ingest succeeds |
| Counts toward the connection limit | Yes, until disconnected or expired | Yes |

### Limits

| Limit | Setting | Default | When exceeded |
| --- | --- | --- | --- |
| Total time | `INGEST_DEADLINE_SECONDS` | 60 s | `504 user_db_timeout`. Checked between embeddings, so one slow step can overrun it |
| Tables per connection | `MAX_TABLES_PER_CONNECTION` | 200 | Generic `500 Connection operation failed` |
| DDL per table | `MAX_DDL_SIZE_BYTES` (constant) | 32 KB | Silently truncated |
| Statement time on the user's DB | `USER_DB_STATEMENT_TIMEOUT_MS` | 15 s | Ingestion fails |
| Connections per user | `MAX_CONNECTIONS_PER_USER` | 3 | `409 connection_limit` |
| Create, re-ingest, delete calls | `CONNECTION_MUTATION_LIMIT` | 10 per minute, shared | `429` |

The browser gives up after 70 seconds, but the server keeps going.

### Expiry and deletion

- A connection expires `CONNECTION_TTL_HOURS` (default 24) after it is created or successfully
  re-ingested.
- The reaper deletes expired connections, and their embeddings by cascade. It also marks `running`
  rows as `failed` when they were **created** more than 5 minutes ago. It runs at server start and
  when connections are listed, created or re-ingested.
- Disconnecting deletes the connection and its embeddings immediately.

## How the queue works

**Not switched on yet.** The table, the queue code and the worker exist, but ingestion still runs
inside the request, as described above.

The queue is the `ingest_jobs` table in SchemaDrill's own database. There is no extra service. A job
holds table definitions, never the connection string, so any server can run it. The definitions are
cleared when the job ends.

| Task | Done by |
| --- | --- |
| Add a job | `add_job()` in `app/connections/jobs.py` |
| Claim, embed, save, retry | The worker thread in each server, `app/connections/worker.py` |
| Take over from a dead server | Any other worker, once the lease ends |
| Delete old jobs | PostgreSQL, by cascade when the connection is deleted |

### Two workers never take the same job

A worker claims a job with `SELECT ... FOR UPDATE SKIP LOCKED` inside an `UPDATE`:

- `FOR UPDATE` locks the row it picks until the claim is committed.
- `SKIP LOCKED` makes other workers pass over a locked row and take the next job. Without it they
  would wait for the first worker.

A unique index also allows only one unfinished job per connection. Adding a second one raises
`ingest_in_progress`.

### Leases

A claim lasts 60 seconds and gets a new random token. The worker renews it about every 5 seconds
while embedding. If its server dies, the lease runs out and another worker takes the job:

| Time | Worker A | Worker B | Job |
| --- | --- | --- | --- |
| 0 s | Claims it, token `aaa` | | running, attempt 1 |
| 20 s | Its server dies or freezes | | running, lease ends within 60 s |
| 80 s | | Claims it, token `bbb` | running, attempt 2 |
| 85 s | If it only froze: tries to save with `aaa` | | Refused, the token is now `bbb` |
| 100 s | | Saves with `bbb` | succeeded |

Worker A's embeddings are lost, but the definitions are in the job, so the user's database isn't
read again. Embeddings are saved all at once, so a half-finished connection can't be queried and a
re-ingest keeps the old rows until the new ones are complete.

### Retries

A failed attempt puts the same job back in the queue, 10 seconds later the first time and 60 seconds
the second. After 3 attempts the job and its connection are marked `failed` in one transaction. A
server that shuts down normally hands its job back at once, and that doesn't count as an attempt.

### When the worker runs

The worker doesn't poll, so an idle server leaves the database alone. It looks for jobs when it
is woken, or when the next retry or lease expiry is due. Waking it also replaces a thread that died.
If the database can't be reached, it tries again after a minute, then waits longer each time, up to
an hour.

### Lock order

Transactions that write to both tables write `tenant_connections` first and `ingest_jobs` second.
Deleting a connection locks them in that order too. In the opposite order, a delete and a save could
each hold the lock the other needs.

## At query time

1. `embed_query()` embeds the question. The vector is not written to either embeddings table.
2. The nearest `top_k` tables (default 6, API range 1 to 10) are selected by cosine distance:
   - Demo: `schema_embeddings`, filtered by schema.
   - User database: `tenant_schema_embeddings`, filtered by `connection_id`, `user_id` and schema.
3. With `fk_expansion`, tables one foreign key away, in either direction, are added. For demos,
   links come from the live catalog. For user databases, they are parsed from the stored DDL.
4. Only the retrieved tables are sent to the model and authorized by the SQL guard. A question
   that needs a table outside this set is rejected, and retries don't retrieve again.

`FULL_SCHEMA_RETRIEVAL=true` skips vector search. Demos then read every table definition from the
live catalog, and user databases use all stored definitions for the schema.

## Keeping embeddings current

Neither path detects schema changes. After tables change, rerun the CLI or re-ingest the
connection. If a user-database query fails with a missing table or column (`42P01`, `42703`), the
response carries the hint `schema_maybe_stale`, and the UI offers **Re-ingest schema**.

## Known problems

Confirmed by running the code against a local PostgreSQL, unless noted. Not fixed yet.

| Problem | Effect |
| --- | --- |
| Re-ingest runs the reaper before looking up the connection | Re-ingesting an **expired** connection deletes it and returns `404`. The `schema_stale` message and the UI still suggest re-ingesting. Add the connection again instead |
| The stale-run check uses `created_at`, not the start of the run | If the reaper runs while a connection older than 5 minutes is re-ingesting, it is shown as `failed` until that run finishes |
| Exceeding the table limit raises a plain `ValueError` | The user sees a generic `500`, not the reason |
| Failed connections count toward the limit | Three failed attempts block new ones until they are disconnected or expire |
| The demo command never deletes | Rows for dropped tables can still be retrieved |
