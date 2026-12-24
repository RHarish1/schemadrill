import logging
import re
import time
from collections.abc import Callable
from typing import Protocol

import psycopg
from psycopg.rows import dict_row

from app.config import Settings, get_settings
from app.db import readonly_connection
from app.embedding import embed_query
from app.models import DDLBlock, RetrievalResult
from app.schema import table_ddls
from app.trace import get_current_trace

logger = logging.getLogger(__name__)


class RetrievalProvider(Protocol):
    def retrieve(self, question: str, db: str, top_k: int) -> list[DDLBlock] | RetrievalResult: ...


def _embed_and_search(
    question: str, search: Callable[[list[float]], list[dict]]
) -> tuple[list[dict], list[dict]]:
    """Embed the question, run the vector search, and record both on the active trace."""
    embed_started = time.perf_counter()
    query_vector = embed_query(question)
    embedding_duration_ms = (time.perf_counter() - embed_started) * 1000
    rows = search(query_vector)
    similarity_scores = [
        {
            "schema_name": row["schema_name"],
            "table_name": row["table_name"],
            "cosine_distance": float(row["cosine_distance"]),
            "cosine_similarity": 1.0 - float(row["cosine_distance"]),
        }
        for row in rows
    ]
    trace = get_current_trace()
    if trace is not None:
        trace.record_embedding(embedding_duration_ms, similarity_scores)
    return rows, similarity_scores


def _whole_schema(rows: list[dict]) -> list[DDLBlock]:
    """Turn the rows of a small schema into blocks, and record that no search was needed."""
    trace = get_current_trace()
    if rows and trace is not None:
        trace.top_k = None
    return [DDLBlock(**row) for row in rows]


class PgVectorRetrievalProvider:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def retrieve(self, question: str, db: str, top_k: int) -> list[DDLBlock] | RetrievalResult:
        blocks = (
            _retrieve_full_schema(db)
            if self.settings.full_schema_retrieval
            else _retrieve_small_schema(db, self.settings.full_schema_max_chars)
            or _retrieve_pgvector(question, db, top_k)
        )
        if not self.settings.enable_fk_expansion:
            table_names = [f"{block.schema_name}.{block.table_name}" for block in blocks]
            logger.info(
                "fk_retrieval_expansion vector_retrieved_tables=%s "
                "fk_expanded_tables=[] final_retrieved_tables=%s",
                table_names,
                table_names,
            )
            return blocks
        return _retrieve_with_fk_expansion(blocks, db)


# Definitions quote a name only when PostgreSQL needs it, with any quote inside it doubled.
_IDENTIFIER = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_]*)'
_FK_REF_PATTERN = re.compile(
    rf"REFERENCES\s+(?:{_IDENTIFIER}\.)?({_IDENTIFIER})\s*\(", re.IGNORECASE
)


def _referenced_tables(ddl_text: str) -> set[str]:
    """Names of the tables a definition's foreign keys point to, without quotes."""
    return {
        name[1:-1].replace('""', '"') if name.startswith('"') else name
        for name in _FK_REF_PATTERN.findall(ddl_text)
    }


class TenantPgVectorRetrievalProvider:
    """Exact cosine scan over tenant_schema_embeddings via the ingest role (no HNSW)."""

    def __init__(self, settings: Settings, *, connection_id: str, user_id: str) -> None:
        self.settings = settings
        self.connection_id = connection_id
        self.user_id = user_id

    def retrieve(self, question: str, db: str, top_k: int) -> list[DDLBlock] | RetrievalResult:
        if self.settings.full_schema_retrieval:
            blocks = self._retrieve_full_schema(db)
        else:
            blocks = self._retrieve_small_schema(db) or self._retrieve_exact_pgvector(
                question, db, top_k
            )

        if not self.settings.enable_fk_expansion:
            return blocks
        return self._expand_fks(blocks, db)

    def _retrieve_exact_pgvector(self, question: str, db: str, top_k: int) -> list[DDLBlock]:
        query = """
            SELECT schema_name, table_name, ddl AS ddl_text,
                   embedding <=> %s::vector AS cosine_distance
            FROM public.tenant_schema_embeddings
            WHERE connection_id = %s AND user_id = %s AND schema_name = %s
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """

        def search(query_vector: list[float]) -> list[dict]:
            with psycopg.connect(self.settings.control_plane_database_url) as connection:
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        query,
                        (query_vector, self.connection_id, self.user_id, db, query_vector, top_k),
                    )
                    return cursor.fetchall()

        rows, _ = _embed_and_search(question, search)

        return [
            DDLBlock(
                schema_name=row["schema_name"],
                table_name=row["table_name"],
                ddl_text=row["ddl_text"],
            )
            for row in rows
        ]

    def _retrieve_small_schema(self, db: str) -> list[DDLBlock]:
        """Every table, or nothing if the definitions are too long to send whole."""
        query = """
            SELECT schema_name, table_name, ddl AS ddl_text
            FROM public.tenant_schema_embeddings
            WHERE connection_id = %(connection)s AND user_id = %(user)s AND schema_name = %(schema)s
              AND (
                SELECT sum(length(ddl)) FROM public.tenant_schema_embeddings
                WHERE connection_id = %(connection)s AND user_id = %(user)s
                  AND schema_name = %(schema)s
              ) <= %(max_chars)s
            ORDER BY table_name
        """
        params = {
            "connection": self.connection_id,
            "user": self.user_id,
            "schema": db,
            "max_chars": self.settings.full_schema_max_chars,
        }
        with psycopg.connect(self.settings.control_plane_database_url) as connection:
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query, params)
                return _whole_schema(cursor.fetchall())

    def _retrieve_full_schema(self, db: str) -> list[DDLBlock]:
        query = """
            SELECT schema_name, table_name, ddl AS ddl_text
            FROM public.tenant_schema_embeddings
            WHERE connection_id = %s AND user_id = %s AND schema_name = %s
            ORDER BY table_name
        """
        with psycopg.connect(self.settings.control_plane_database_url) as connection:
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query, (self.connection_id, self.user_id, db))
                rows = cursor.fetchall()
        return [DDLBlock(**row) for row in rows]

    def _expand_fks(self, blocks: list[DDLBlock], db: str) -> RetrievalResult:
        if not blocks:
            return RetrievalResult(blocks=[], fk_added=[])
        all_blocks = self._retrieve_full_schema(db)
        by_table = {block.table_name: block for block in all_blocks}
        original_tables = {block.table_name for block in blocks}

        neighbor_tables: set[str] = set()
        for block in blocks:
            neighbor_tables |= _referenced_tables(block.ddl_text)
        for candidate in all_blocks:
            if _referenced_tables(candidate.ddl_text) & original_tables:
                neighbor_tables.add(candidate.table_name)

        expanded_names = sorted(neighbor_tables - original_tables)
        added_blocks = [by_table[name] for name in expanded_names if name in by_table]
        final_blocks = blocks + added_blocks
        fk_added = [f"{b.schema_name}.{b.table_name}" for b in added_blocks]
        return RetrievalResult(blocks=final_blocks, fk_added=fk_added)


_PROVIDER_FACTORIES: dict[str, Callable[[Settings], RetrievalProvider]] = {
    "pgvector": PgVectorRetrievalProvider,
}


def get_retrieval_provider(settings: Settings | None = None) -> RetrievalProvider:
    settings = settings or get_settings()
    try:
        return _PROVIDER_FACTORIES[settings.retrieval_backend.lower()](settings)
    except KeyError as error:
        supported = ", ".join(sorted(_PROVIDER_FACTORIES))
        raise ValueError(
            f"Unsupported retrieval backend {settings.retrieval_backend!r}; choose {supported}"
        ) from error


def _retrieve_pgvector(question: str, db: str, top_k: int) -> list[DDLBlock]:
    query = """
        SELECT schema_name, table_name, ddl_text,
               embedding <=> %s::vector AS cosine_distance
        FROM schema_embeddings
        WHERE schema_name = %s
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """

    def search(query_vector: list[float]) -> list[dict]:
        with readonly_connection() as connection:
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query, (query_vector, db, query_vector, top_k))
                return cursor.fetchall()

    rows, similarity_scores = _embed_and_search(question, search)

    logger.info(
        "vector_similarity_results db=%s question=%r top_k=%d results=%s",
        db,
        question,
        top_k,
        similarity_scores,
    )
    return [DDLBlock(**row) for row in rows]


def _retrieve_small_schema(db: str, max_chars: int) -> list[DDLBlock]:
    """Every table, or nothing if the definitions are too long to send whole."""
    query = """
        SELECT schema_name, table_name, ddl_text
        FROM schema_embeddings
        WHERE schema_name = %(schema)s
          AND (SELECT sum(length(ddl_text)) FROM schema_embeddings WHERE schema_name = %(schema)s)
              <= %(max_chars)s
        ORDER BY table_name
    """
    with readonly_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(query, {"schema": db, "max_chars": max_chars})
            blocks = _whole_schema(cursor.fetchall())
    logger.info("small_schema_results db=%s tables=%d", db, len(blocks))
    return blocks


def _retrieve_full_schema(db: str) -> list[DDLBlock]:
    with readonly_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = %s AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """,
                (db,),
            )
            table_names = [row["table_name"] for row in cursor.fetchall()]
        blocks = [
            DDLBlock(schema_name=db, table_name=table_name, ddl_text=ddl)
            for table_name, ddl in table_ddls(connection, db, table_names).items()
        ]
    logger.info(
        "full_schema_results db=%s tables=%d context_characters=%d",
        db,
        len(blocks),
        sum(len(block.ddl_text) for block in blocks),
    )
    return blocks


def _retrieve_with_fk_expansion(blocks: list[DDLBlock], db: str) -> RetrievalResult:
    original_keys = {(block.schema_name, block.table_name) for block in blocks}
    if not original_keys:
        logger.info(
            "fk_retrieval_expansion vector_retrieved_tables=[] fk_expanded_tables=[] "
            "final_retrieved_tables=[]"
        )
        return RetrievalResult(blocks=[], fk_added=[])

    retrieved_in_db = sorted(key for key in original_keys if key[0] == db)
    table_names = sorted({table_name for _, table_name in retrieved_in_db})
    # pg_catalog, not information_schema: the latter hides foreign keys from SELECT-only roles.
    catalog_query = """
        SELECT DISTINCT
               source_namespace.nspname AS table_schema,
               source.relname AS table_name,
               target_namespace.nspname AS referenced_schema,
               target.relname AS referenced_table
        FROM pg_catalog.pg_constraint AS fk
        JOIN pg_catalog.pg_class AS source ON source.oid = fk.conrelid
        JOIN pg_catalog.pg_namespace AS source_namespace
          ON source_namespace.oid = source.relnamespace
        JOIN pg_catalog.pg_class AS target ON target.oid = fk.confrelid
        JOIN pg_catalog.pg_namespace AS target_namespace
          ON target_namespace.oid = target.relnamespace
        WHERE fk.contype = 'f'
          AND (
              (source_namespace.nspname = %s AND source.relname = ANY(%s))
              OR (target_namespace.nspname = %s AND target.relname = ANY(%s))
          )
    """
    with readonly_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(catalog_query, (db, table_names, db, table_names))
            neighbor_rows = cursor.fetchall()

            neighbor_keys = {(row["table_schema"], row["table_name"]) for row in neighbor_rows}
            neighbor_keys.update(
                (row["referenced_schema"], row["referenced_table"]) for row in neighbor_rows
            )
            expanded_keys = sorted(neighbor_keys - original_keys)
            if not expanded_keys:
                final_blocks = blocks
            else:
                ddl_query = """
                    SELECT schema_name, table_name, ddl_text
                    FROM schema_embeddings
                    WHERE (schema_name, table_name) IN (
                        SELECT * FROM unnest(%s::text[], %s::text[])
                    )
                """
                cursor.execute(
                    ddl_query,
                    (
                        [schema_name for schema_name, _ in expanded_keys],
                        [table_name for _, table_name in expanded_keys],
                    ),
                )
                ddl_by_key = {
                    (row["schema_name"], row["table_name"]): DDLBlock(**row)
                    for row in cursor.fetchall()
                }
                added_blocks = [ddl_by_key[key] for key in expanded_keys if key in ddl_by_key]
                final_blocks = blocks + added_blocks

    final_keys = {(block.schema_name, block.table_name) for block in final_blocks}
    fk_added = [
        f"{schema_name}.{table_name}"
        for schema_name, table_name in expanded_keys
        if (schema_name, table_name) in final_keys
    ]
    logger.info(
        "fk_retrieval_expansion vector_retrieved_tables=%s fk_expanded_tables=%s "
        "final_retrieved_tables=%s",
        [f"{block.schema_name}.{block.table_name}" for block in blocks],
        fk_added,
        [f"{block.schema_name}.{block.table_name}" for block in final_blocks],
    )
    return RetrievalResult(blocks=final_blocks, fk_added=fk_added)
