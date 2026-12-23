from psycopg import Connection

# quote_ident() adds quotes only where PostgreSQL needs them ("createdAt", "Free Meal Count"),
# so the model copies names that actually resolve and plain names stay plain.
_COLUMNS_SQL = """
SELECT table_name, quote_ident(column_name), data_type, is_nullable
FROM information_schema.columns
WHERE table_schema = %s AND table_name = ANY(%s)
ORDER BY table_name, ordinal_position
"""

# pg_catalog, not information_schema: the latter hides foreign keys from SELECT-only roles.
# unnest() over both key arrays keeps each column paired with the one it references.
_FOREIGN_KEYS_SQL = """
SELECT source.relname,
       string_agg(quote_ident(source_column.attname), ', ' ORDER BY key.position),
       quote_ident(target.relname),
       string_agg(quote_ident(target_column.attname), ', ' ORDER BY key.position)
FROM pg_catalog.pg_constraint AS fk
JOIN pg_catalog.pg_class AS source ON source.oid = fk.conrelid
JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = source.relnamespace
JOIN pg_catalog.pg_class AS target ON target.oid = fk.confrelid
CROSS JOIN LATERAL unnest(fk.conkey, fk.confkey)
  WITH ORDINALITY AS key(source_number, target_number, position)
JOIN pg_catalog.pg_attribute AS source_column
  ON source_column.attrelid = fk.conrelid AND source_column.attnum = key.source_number
JOIN pg_catalog.pg_attribute AS target_column
  ON target_column.attrelid = fk.confrelid AND target_column.attnum = key.target_number
WHERE fk.contype = 'f' AND namespace.nspname = %s AND source.relname = ANY(%s)
  -- Don't describe tables this role can't read.
  AND has_any_column_privilege(fk.confrelid, 'SELECT')
  -- Skip the per-partition copies of a key that references a partitioned table.
  AND NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_constraint AS parent
    WHERE parent.oid = fk.conparentid AND parent.conrelid = fk.conrelid
  )
GROUP BY fk.oid, fk.conname, source.relname, target.relname
ORDER BY source.relname, fk.conname
"""


def _quote_identifiers(connection: Connection, names: list[str]) -> list[str]:
    rows = connection.execute(
        "SELECT quote_ident(name) FROM unnest(%s::text[]) WITH ORDINALITY AS n(name, position) "
        "ORDER BY position",
        (names,),
    ).fetchall()
    return [row[0] for row in rows]


def table_ddls(connection: Connection, schema_name: str, table_names: list[str]) -> dict[str, str]:
    """Describe many tables in a fixed number of round trips, however many tables there are."""
    if not table_names:
        return {}
    quoted_schema, *quoted_tables = _quote_identifiers(connection, [schema_name, *table_names])
    body: dict[str, list[str]] = {name: [] for name in table_names}
    for table, column, data_type, nullable in connection.execute(
        _COLUMNS_SQL, (schema_name, table_names)
    ).fetchall():
        body[table].append(f"  {column} {data_type}{' NOT NULL' if nullable == 'NO' else ''}")
    for table, columns, target, target_columns in connection.execute(
        _FOREIGN_KEYS_SQL, (schema_name, table_names)
    ).fetchall():
        body[table].append(f"  FOREIGN KEY ({columns}) REFERENCES {target}({target_columns})")
    ddls = {}
    for name, quoted in zip(table_names, quoted_tables, strict=True):
        lines = ",\n".join(body[name])
        ddls[name] = f"CREATE TABLE {quoted_schema}.{quoted} (\n{lines}\n);"
    return ddls
