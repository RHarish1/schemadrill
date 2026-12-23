#!/usr/bin/env bash
# Prepare BIRD Mini-Dev: 11 databases, one schema each, in their own database next to pgvector.
# Needs Docker, and Python with requirements.txt installed. Running it again starts afresh.
set -euo pipefail
cd "$(dirname "$0")/../.."

IMAGE=3036197201/bird-mini-dev-postgresql@sha256:df7eca1543cde99ab9cf32702ef7d2b45195ba1c57d83a9546bbcb6fd4c7479d
REVISION=5b256b5a9c17478f06ed6912612e9a14d17065c8
DATABASE=bird_benchmark
OUT=benchmark-results/bird

sql() { docker compose exec -T db psql -qX -v ON_ERROR_STOP=1 -U schemadrill_admin "$@"; }

mkdir -p "$OUT"
curl -fsSL --retry 5 -o "$OUT/questions.jsonl" \
  "https://huggingface.co/datasets/birdsql/bird_mini_dev/resolve/$REVISION/data/mini_dev_postgresql.jsonl"

docker compose up -d db
# Over TCP: while the image sets itself up, its temporary server only answers on the socket.
until docker compose exec -T db pg_isready -q -h 127.0.0.1 -U schemadrill_admin; do sleep 1; done

sql -d postgres -c "DROP DATABASE IF EXISTS $DATABASE" -c "CREATE DATABASE $DATABASE"
schemas=$(docker run --rm --entrypoint ls "$IMAGE" /opt/bird/dumps | sed 's/\.dump$//')
for schema in $schemas; do
  echo "Loading $schema"
  # Every dump fills "public", so rename it out of the way of the next one.
  docker run --rm --entrypoint cat "$IMAGE" "/opt/bird/dumps/$schema.dump" |
    docker compose exec -T db pg_restore --exit-on-error --no-owner --no-acl \
      -U schemadrill_admin -d "$DATABASE"
  sql -d "$DATABASE" -c "ALTER SCHEMA public RENAME TO $schema" -c "CREATE SCHEMA public"
done

sql -d "$DATABASE" <scripts/init.sql
for schema in $schemas; do
  sql -d "$DATABASE" -c "GRANT USAGE ON SCHEMA $schema TO schemadrill_readonly" \
    -c "GRANT SELECT ON ALL TABLES IN SCHEMA $schema TO schemadrill_readonly"
done
# BIRD's server runs on Hong Kong time, which decides the day a timestamp falls on. 30 seconds is
# its time limit. Without parallel workers, a sum of floats always adds up in the same order.
sql -d "$DATABASE" -c "ALTER DATABASE $DATABASE SET timezone = 'Asia/Hong_Kong'" \
  -c "ALTER DATABASE $DATABASE SET max_parallel_workers_per_gather = 0" \
  -c "ALTER ROLE schemadrill_readonly IN DATABASE $DATABASE SET statement_timeout = '30s'" \
  -c "ANALYZE"

echo "Embedding the tables"
INGEST_DATABASE_URL="postgresql://schemadrill_admin:schemadrill@localhost:5432/$DATABASE" \
  python -c 'import sys; from ingest.schema_ingest import ingest_schema
for schema in sys.argv[1:]: ingest_schema(schema)' $schemas
