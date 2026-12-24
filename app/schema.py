from psycopg import Connection

# quote_ident() adds quotes only where PostgreSQL needs them ("createdAt", "Free Meal Count"),
# so the model copies names that actually resolve and plain names stay plain.
# information_schema only says "USER-DEFINED" for an enum and "ARRAY" for a list.
_COLUMNS_SQL = """
SELECT table_name, quote_ident(column_name),
       CASE WHEN data_type IN ('USER-DEFINED', 'ARRAY') THEN (
         SELECT format_type(atttypid, atttypmod) FROM pg_catalog.pg_attribute
         WHERE attrelid = format('%%I.%%I', table_schema, table_name)::regclass
           AND attnum = ordinal_position
       ) ELSE data_type END,
       is_nullable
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

# A table with a very long rule or list of values is described without it, so that it
# can't crowd out the other tables.
MAX_RULE_LENGTH = 1000

# These two read what the definition allows, never what the rows contain.
_CHECKS_SQL = """
SELECT source.relname, pg_get_constraintdef(rule.oid, true)
FROM pg_catalog.pg_constraint AS rule
JOIN pg_catalog.pg_class AS source ON source.oid = rule.conrelid
JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = source.relnamespace
WHERE rule.contype = 'c' AND namespace.nspname = %s AND source.relname = ANY(%s)
  AND length(pg_get_constraintdef(rule.oid, true)) <= %s
  -- Don't name columns this role can't read.
  AND NOT EXISTS (
    SELECT 1 FROM unnest(rule.conkey) AS key(number)
    WHERE NOT has_column_privilege(rule.conrelid, key.number, 'SELECT')
  )
ORDER BY source.relname, rule.conname
"""

_ENUMS_SQL = """
SELECT used.relname, format_type(used.enum_type, NULL), allowed.labels
FROM (
  SELECT DISTINCT source.relname, enum_type.oid AS enum_type
  FROM pg_catalog.pg_attribute AS attribute
  JOIN pg_catalog.pg_class AS source ON source.oid = attribute.attrelid
  JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = source.relnamespace
  -- typarray matches a column that holds a list of the enum's values.
  JOIN pg_catalog.pg_type AS enum_type
    ON enum_type.typtype = 'e' AND attribute.atttypid IN (enum_type.oid, enum_type.typarray)
  WHERE namespace.nspname = %s AND source.relname = ANY(%s) AND attribute.attnum > 0
    AND has_column_privilege(source.oid, attribute.attnum, 'SELECT')
) AS used
CROSS JOIN LATERAL (
  SELECT string_agg(quote_literal(enumlabel), ', ' ORDER BY enumsortorder) AS labels
  FROM pg_catalog.pg_enum WHERE enumtypid = used.enum_type
) AS allowed
WHERE length(allowed.labels) <= %s
ORDER BY 1, 2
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
    for table, rule in connection.execute(
        _CHECKS_SQL, (schema_name, table_names, MAX_RULE_LENGTH)
    ).fetchall():
        body[table].append(f"  {rule}")
    enums: dict[str, str] = dict.fromkeys(table_names, "")
    for table, enum, labels in connection.execute(
        _ENUMS_SQL, (schema_name, table_names, MAX_RULE_LENGTH)
    ).fetchall():
        enums[table] += f"\nCREATE TYPE {enum} AS ENUM ({labels});"
    ddls = {}
    for name, quoted in zip(table_names, quoted_tables, strict=True):
        lines = ",\n".join(body[name])
        ddls[name] = f"CREATE TABLE {quoted_schema}.{quoted} (\n{lines}\n);{enums[name]}"
    return ddls
