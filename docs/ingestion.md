# Ingestion and the queue

How table definitions become embeddings, when that happens, where they are stored, and how they
are used at query time. For the reasons, see [decisions](decisions.md#the-job-queue).

## In short

- A table embedding is created when a schema is **ingested**, never when a question is asked.
- One embedding is made per table, from that table's generated DDL text. **Table rows are never
  embedded.**
- There are two independent paths with separate storage:

| | Demo schemas | User-connected databases |
| --- | --- | --- |
| Code | `ingest/schema_ingest.py` | `app/connections/`: `ingest.py` reads, `worker.py` embeds |
| Trigger | Someone runs the CLI | `POST /api/connections` or `POST /api/connections/{id}/reingest` |
| Runs in | A manual command (also CI) | The request reads the tables. A background worker embeds them |
| Stored in | `public.schema_embeddings` | `public.tenant_schema_embeddings` |
| Key | `(schema_name, table_name)` | `(connection_id, schema_name, table_name)` |
| Vector search | HNSW cosine index | Exact cosine scan of one connection's schema |
| Written with | `INGEST_DATABASE_URL` | `Settings.control_plane_database_url` |
| Tables read | Base tables in the schema | Ordinary and partitioned tables the role can `SELECT` |
| Lifetime | Until overwritten or deleted by hand | Until disconnect or expiry (24 hours by default) |

The user's database is only ever read. Embeddings for user databases are written to SchemaDrill's
own database.

## What gets embedded

`table_ddls()` in `app/schema.py` builds the text for all of a schema's tables in five queries, however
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
| Schema and table name | Primary keys and unique constraints |
| Column names, types and `NOT NULL`, in column order | Defaults, precision and scale, column comments |
| Foreign keys, including multi-column keys | Indexes, row counts |
| `CHECK` rules, and the values of an enum type | Anything from the rows |

If the definition says which values a column allows, the model sees them:

```sql
CREATE TABLE shop.shipment (
  status shop.ship_status NOT NULL,
  kind text,
  CHECK (kind = ANY (ARRAY['air'::text, 'sea'::text]))
);
CREATE TYPE shop.ship_status AS ENUM ('pending', 'delivered', 'cancelled');
```

A rule or list longer than 1,000 characters is left out, and so is a rule about a column the role can't read.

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
    participant W as Worker

    B->>A: POST /api/connections (X-DB-Url, label, schemas)
    A->>A: verify JWT, rate limit, validate the URL and host
    A->>S: start_connection
    S->>C: clean up old connections, check connection limit
    S->>U: connect (TLS, read-only transaction), verify role
    loop each selected schema
        S->>U: list readable tables, then read all their columns and foreign keys
    end
    Note over S,U: The connection string isn't used after this point
    S->>C: lock this user, check the limit again, INSERT connection 'running' and its job, COMMIT
    A-->>B: 202, job ID, Location: /api/ingest-jobs/{id}
    A->>W: wake
    W->>C: claim the job
    loop each table
        W->>W: embed_passage()
        W->>C: about every 5 seconds: renew the lease, report progress
    end
    W->>C: replace the embeddings, connection 'ready', job 'succeeded', COMMIT
    loop every 3 seconds, while the page is visible
        B->>A: GET /api/ingest-jobs/{id}
        A-->>B: status, tables done, attempt
    end
```

`POST /api/connections/inspect` is a separate, earlier step. It lists schemas and stores nothing.
Its table counts include views and materialized views, which ingestion skips, so the ingested
count can be lower.

### Connecting twice by accident

The page sends a random `Idempotency-Key` with each connect attempt, and the same one when the user clicks
**Connect** again after an error. The key is saved with the connection, so the second request returns the
first one's connection. `start_connection()` looks for the key twice:

1. Before reading the user's database, so a repeated request doesn't wake it.
2. Under the per-user lock, just before saving, for two requests that arrive together.

Both come before the limit check. Otherwise, repeating the request that took the last place would be
refused. See the [API reference](api-reference.md#repeating-a-connect-request) for the answers.

The page forgets the key when the user changes the label or schemas, closes the dialog or reloads. An
attempt after that can still add the database a second time.

### Re-ingest

`start_reingest()` requires the host, database and role in the new string to match the stored
connection, otherwise it returns `connection_mismatch`. It reads the tables again, using the schemas
chosen when the connection was created, and queues a job. The old embeddings stay until the job
replaces them in one transaction. Success restarts the expiry.

While a job is unfinished, another re-ingest returns `409 ingest_in_progress`. An expired or failed
connection can be re-ingested, and the connection limit is checked again.

### States

| `ingest_status` | Meaning | Can be queried |
| --- | --- | --- |
| `running` | It has an unfinished job | No (`409 connection_not_ready`) |
| `ready` | All rows committed | Yes, until it expires (`409 schema_stale` after) |
| `failed` | All attempts failed | No (`409 connection_not_ready`) |

### When something fails

**Before the 202**, for example a rejected login or an unreachable database: the request returns the
error and nothing is saved. A connection being re-ingested keeps its status and embeddings.

**After the 202**, the worker retries. When all attempts have failed:

| | New connection | Re-ingest |
| --- | --- | --- |
| Embedding rows | None | The old rows remain |
| Status | `failed` | `failed` |
| Queryable | No | No, until a re-ingest succeeds |
| Counts toward the connection limit | No | No |

The page then asks for a re-ingest. That takes one click if the tab still has the connection string.

### Limits

| Limit | Setting | Default | When exceeded |
| --- | --- | --- | --- |
| Tables per connection | `MAX_TABLES_PER_CONNECTION` | 200 | `422 too_many_tables` |
| DDL per table | `MAX_DDL_SIZE_BYTES` (constant) | 32 KB | Silently truncated |
| Statement time on the user's DB | `USER_DB_STATEMENT_TIMEOUT_MS` | 15 s | The request fails |
| Attempts per job | `MAX_ATTEMPTS` (constant) | 3 | The job and connection are marked `failed` |
| Connections per user | `MAX_CONNECTIONS_PER_USER` | 3 | `409 connection_limit` |
| Create, re-ingest, delete calls | `CONNECTION_MUTATION_LIMIT` | 10 per minute, shared | `429` |

Embedding has no time limit of its own. A worker that stops making progress loses its lease.

### Expiry and deletion

- A connection expires `CONNECTION_TTL_HOURS` (default 24) after its last successful ingestion.
- The reaper deletes expired connections, and their embeddings and jobs by cascade. It skips
  `running` ones, because they are being renewed. It runs at server start and when connections are
  listed or created.
- Disconnecting deletes the connection, its embeddings and its jobs immediately.

## How the queue works

The queue is the `ingest_jobs` table in SchemaDrill's own database. There is no extra service. A job
holds table definitions, never the connection string, so any server can run it. The definitions are
cleared when the job ends.

| Task | Done by |
| --- | --- |
| Add a job | The connect or re-ingest request, with `add_job()` in `app/connections/jobs.py` |
| Claim, embed, save, retry | The worker thread in each server, `app/connections/worker.py` |
| Take over from a dead server | Any other worker, once the lease ends |
| Delete old jobs | PostgreSQL, by cascade when the connection is deleted |

### Two workers never take the same job

A worker claims a job with `SELECT ... FOR UPDATE SKIP LOCKED` inside an `UPDATE`:

- `FOR UPDATE` locks the row it picks until the claim is committed.
- `SKIP LOCKED` makes other workers pass over a locked row and take the next job. Without it they
  would wait for the first worker.

A unique index also allows only one unfinished job per connection.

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

The worker doesn't poll, so an idle server leaves the database alone. It looks for jobs when the server
starts, when a job is added, when a page asks about an unfinished job, and when the next retry or lease
expiry is due. Waking it also replaces a thread that died.
If the database can't be reached, it tries again after a minute, then waits longer each time, up to
an hour.

Cloud Run needs `--no-cpu-throttling`. Otherwise it nearly stops the CPU once the response is sent, and
the worker with it.

### Lock order

Transactions that write to both tables write `tenant_connections` first and `ingest_jobs` second.
Deleting a connection locks them in that order too. In the opposite order, a delete and a save could
each hold the lock the other needs.

## At query time

If the schema's stored definitions fit in `FULL_SCHEMA_MAX_CHARS` (20,000 characters), all of its tables are used and nothing
is searched. Otherwise:

1. `embed_query()` embeds the question. The vector is not written to either embeddings table.
2. The nearest `top_k` tables (default 6, API range 1 to 10) are selected by cosine distance:
   - Demo: `schema_embeddings`, filtered by schema.
   - User database: `tenant_schema_embeddings`, filtered by `connection_id`, `user_id` and schema.
3. With `fk_expansion`, tables one foreign key away, in either direction, are added. For demos,
   links come from the live catalog. For user databases, they are parsed from the stored DDL.
4. Only the retrieved tables are sent to the model and authorized by the SQL guard. A question
   that needs a table outside this set is rejected, and retries don't retrieve again.

`FULL_SCHEMA_RETRIEVAL=true` skips vector search at any size. Demos then read every table definition from the
live catalog, and user databases use all stored definitions for the schema.

## Keeping embeddings current

Neither path detects schema changes. After tables change, rerun the CLI or re-ingest the
connection. If a user-database query fails with a missing table or column (`42P01`, `42703`), the
response carries the hint `schema_maybe_stale`, and the UI offers **Re-ingest schema**.

## Known problems

Not fixed yet.

| Problem | Effect |
| --- | --- |
| Listing connections deletes expired ones | If that happens before a re-ingest, the re-ingest returns `404` and the user has to connect again. This is what keeps table definitions from being stored long after 24 hours |
| The demo command never deletes | Rows for dropped tables can still be retrieved |
