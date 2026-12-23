from typing import NamedTuple

import psycopg

from app.config import Settings
from app.schema import table_ddls

MAX_DDL_SIZE_BYTES = 32 * 1024  # 32 KB per table DDL cap


class TooManyTablesError(Exception):
    def __init__(self, limit: int):
        self.code = "too_many_tables"
        self.message = (
            f"The selected schemas have more than {limit} tables, the limit for one connection. "
            "Select fewer schemas, or give the role access to fewer tables."
        )
        super().__init__(self.message)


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
            raise TooManyTablesError(max_tables)
        for table_name, ddl in table_ddls(user_conn, schema_name, tables).items():
            # Cut by bytes, and drop a character that the cut would split.
            capped = ddl.encode("utf-8")[:MAX_DDL_SIZE_BYTES].decode("utf-8", errors="ignore")
            definitions.append(TableDefinition(schema_name, table_name, capped))
    return definitions
