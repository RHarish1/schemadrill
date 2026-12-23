import time
from typing import NamedTuple
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector

from app.config import Settings, get_settings
from app.connections.validate import DatabaseTimeoutError
from app.embedding import embed_passage
from app.schema import table_ddls

MAX_DDL_SIZE_BYTES = 32 * 1024  # 32 KB per table DDL cap


class TableDefinition(NamedTuple):
    schema_name: str
    table_name: str
    ddl: str


def read_table_definitions(
    user_conn: psycopg.Connection, schemas: list[str], settings: Settings
) -> list[TableDefinition]:
    """Describe every table the role can read, up to MAX_TABLES_PER_CONNECTION."""
    max_tables = settings.max_tables_per_connection
    definitions: list[TableDefinition] = []
    for schema_name in schemas:
        rows = user_conn.execute(
            """
            SELECT c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND c.relkind IN ('r', 'p')
              AND has_table_privilege(current_user, c.oid, 'SELECT')
            ORDER BY c.relname
            """,
            (schema_name,),
        ).fetchall()
        tables = [row[0] for row in rows]
        if len(definitions) + len(tables) > max_tables:
            raise ValueError(
                f"Schema exceeds maximum table limit ({max_tables} tables per connection)."
            )
        for table_name, ddl in table_ddls(user_conn, schema_name, tables).items():
            # Cut by bytes, and drop a character that the cut would split.
            capped = ddl.encode("utf-8")[:MAX_DDL_SIZE_BYTES].decode("utf-8", errors="ignore")
            definitions.append(TableDefinition(schema_name, table_name, capped))
    return definitions


def ingest_user_schemas(
    admin_conn: psycopg.Connection,
    user_conn: psycopg.Connection,
    connection_id: UUID | str,
    user_id: str,
    schemas: list[str],
    settings: Settings | None = None,
) -> int:
    """
    Ingest table DDL and compute embeddings for user-selected schemas.
    Runs with a hard deadline (INGEST_DEADLINE_SECONDS).
    Caps total tables at MAX_TABLES_PER_CONNECTION.
    Inserts into tenant_schema_embeddings via admin_conn.
    Returns total tables ingested.
    """
    settings = settings or get_settings()
    deadline = time.monotonic() + settings.ingest_deadline_seconds

    register_vector(admin_conn)
    definitions = read_table_definitions(user_conn, schemas, settings)
    # Embedding can outlast the idle-in-transaction timeout set on this connection, and the user's
    # database would then close it. Nothing more is read, so end the transaction now.
    user_conn.commit()

    for definition in definitions:
        if time.monotonic() > deadline:
            raise DatabaseTimeoutError(
                f"Schema ingestion timed out after {settings.ingest_deadline_seconds}s.",
                code="user_db_timeout",
            )
        admin_conn.execute(
            """
            INSERT INTO public.tenant_schema_embeddings
              (connection_id, user_id, schema_name, table_name, ddl, embedding)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (connection_id, schema_name, table_name)
            DO UPDATE SET
              ddl = EXCLUDED.ddl,
              embedding = EXCLUDED.embedding
            """,
            (str(connection_id), user_id, *definition, embed_passage(definition.ddl)),
        )
    return len(definitions)
