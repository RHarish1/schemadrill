CREATE TABLE IF NOT EXISTS public.tenant_connections (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id text NOT NULL REFERENCES public.users(user_id) ON DELETE CASCADE,
  label text NOT NULL,
  host text NOT NULL,
  database text NOT NULL,
  role_name text NOT NULL,
  schemas text[] NOT NULL,
  ingest_status text NOT NULL CHECK (ingest_status IN ('running', 'ready', 'failed')),
  table_count int NOT NULL DEFAULT 0,
  ingested_at timestamptz,
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Sent by the client, so that a repeated connect request returns the first one's connection.
ALTER TABLE public.tenant_connections
  ADD COLUMN IF NOT EXISTS idempotency_key text;

CREATE INDEX IF NOT EXISTS tenant_connections_user_id_idx
  ON public.tenant_connections(user_id);

CREATE UNIQUE INDEX IF NOT EXISTS tenant_connections_idempotency_key_idx
  ON public.tenant_connections(user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.tenant_schema_embeddings (
  connection_id uuid NOT NULL REFERENCES public.tenant_connections(id) ON DELETE CASCADE,
  user_id text NOT NULL,
  schema_name text NOT NULL,
  table_name text NOT NULL,
  ddl text NOT NULL,
  embedding vector(384) NOT NULL,
  PRIMARY KEY (connection_id, schema_name, table_name)
);

CREATE INDEX IF NOT EXISTS tenant_schema_embeddings_user_conn_idx
  ON public.tenant_schema_embeddings(user_id, connection_id);

-- Background ingestion. Holds table definitions only, never the connection string.
CREATE TABLE IF NOT EXISTS public.ingest_jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  connection_id uuid NOT NULL REFERENCES public.tenant_connections(id) ON DELETE CASCADE,
  user_id text NOT NULL,
  status text NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
  definitions jsonb, -- [[schema, table, ddl], ...]. Cleared when the job ends.
  tables_total int NOT NULL,
  tables_done int NOT NULL DEFAULT 0,
  attempts int NOT NULL DEFAULT 0,
  run_after timestamptz, -- When to retry. NULL means now.
  lease_token uuid,
  lease_expires_at timestamptz,
  error_code text,
  created_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE INDEX IF NOT EXISTS ingest_jobs_connection_id_idx
  ON public.ingest_jobs(connection_id);

-- At most one unfinished job per connection.
CREATE UNIQUE INDEX IF NOT EXISTS ingest_jobs_one_active_idx
  ON public.ingest_jobs(connection_id) WHERE status IN ('queued', 'running');

REVOKE ALL ON public.tenant_connections, public.tenant_schema_embeddings, public.ingest_jobs
  FROM schemadrill_readonly;
