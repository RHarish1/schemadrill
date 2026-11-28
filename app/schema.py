from psycopg import Connection


def table_ddl(connection: Connection, schema_name: str, table_name: str) -> str:
    columns = connection.execute(
        """
        SELECT column_name, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position
        """,
        (schema_name, table_name),
    ).fetchall()
    # pg_catalog, not information_schema: the latter hides foreign keys from SELECT-only roles.
    # unnest() over both key arrays keeps each column paired with the one it references.
    foreign_keys = connection.execute(
        """
        SELECT string_agg(source_column.attname, ', ' ORDER BY key.position),
               target.relname,
               string_agg(target_column.attname, ', ' ORDER BY key.position)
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
        WHERE fk.contype = 'f' AND namespace.nspname = %s AND source.relname = %s
          -- Don't describe tables this role can't read.
          AND has_any_column_privilege(fk.confrelid, 'SELECT')
          -- Skip the per-partition copies of a key that references a partitioned table.
          AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_constraint AS parent
            WHERE parent.oid = fk.conparentid AND parent.conrelid = fk.conrelid
          )
        GROUP BY fk.oid, fk.conname, target.relname
        ORDER BY fk.conname
        """,
        (schema_name, table_name),
    ).fetchall()
    lines = [f"CREATE TABLE {schema_name}.{table_name} ("]
    lines.extend(
        f"  {name} {data_type}{' NOT NULL' if nullable == 'NO' else ''},"
        for name, data_type, nullable in columns
    )
    lines.extend(
        f"  FOREIGN KEY ({column}) REFERENCES {target_table}({target_column}),"
        for column, target_table, target_column in foreign_keys
    )
    if len(lines) > 1:
        lines[-1] = lines[-1].rstrip(",")
    lines.append(");")
    return "\n".join(lines)
