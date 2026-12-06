"""PostgreSQL + pgvector implementation of ``DocumentStore``.

Connections are opened per operation in this slice; a pool replaces ``_conn``
when the long-running API service lands.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from importlib import resources
from typing import Any

import psycopg
from psycopg.rows import dict_row

from open_context.core.models import Chunk, Document, Location, SourceInfo

_LOCK_ID = 0x0C0_17E87  # advisory lock key for migrations


class SchemaMismatchError(RuntimeError):
    """The database index was built with a different embedding model/dimension."""


def _migrations() -> list[tuple[int, str]]:
    pkg = resources.files("open_context.core.store") / "migrations"
    out: list[tuple[int, str]] = []
    for entry in pkg.iterdir():
        if entry.name.endswith(".sql"):
            out.append((int(entry.name.split("_", 1)[0]), entry.read_text(encoding="utf-8")))
    return sorted(out)


class PgStore:
    """Document store on PostgreSQL with pgvector."""

    def __init__(self, url: str, embedding_model: str, embedding_dim: int) -> None:
        if not url:
            raise ValueError("database url is empty (set OC_DATABASE_URL)")
        self._url = url
        self._model = embedding_model
        self._dim = embedding_dim

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        with psycopg.connect(self._url, row_factory=dict_row) as conn:
            yield conn

    # -- schema -----------------------------------------------------------------

    def ensure_schema(self) -> None:
        """Apply pending migrations and check the embedding model matches."""
        with psycopg.connect(self._url, autocommit=False) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS oc_meta (key text PRIMARY KEY, value text NOT NULL)"
            )
            meta: dict[str, str] = dict(conn.execute("SELECT key, value FROM oc_meta").fetchall())
            version = int(meta.get("schema_version", "0"))
            if "embedding_dim" in meta and (
                int(meta["embedding_dim"]) != self._dim or meta["embedding_model"] != self._model
            ):
                raise SchemaMismatchError(
                    f"store was built with {meta['embedding_model']} (dim "
                    f"{meta['embedding_dim']}) but config uses {self._model} (dim {self._dim}). "
                    "Re-create the database or change the embedding config."
                )
            for num, sql in _migrations():
                if num > version:
                    conn.execute(sql.replace("{dim}", str(int(self._dim))).encode())
                    version = num
            for key, value in (
                ("schema_version", str(version)),
                ("embedding_model", self._model),
                ("embedding_dim", str(self._dim)),
            ):
                conn.execute(
                    "INSERT INTO oc_meta (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (key, value),
                )
            conn.commit()

    # -- sources ----------------------------------------------------------------

    def upsert_source(self, source: SourceInfo) -> None:
        """See ``DocumentStore.upsert_source``."""
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO sources (id, kind, description, stale_after_days)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind,
                    description = EXCLUDED.description,
                    stale_after_days = EXCLUDED.stale_after_days,
                    updated_at = now()
                """,
                (source.id, source.kind, source.description, source.stale_after_days),
            )

    def mark_source_ingested(self, source_id: str, at: datetime) -> None:
        """See ``DocumentStore.mark_source_ingested``."""
        with self._conn() as conn:
            conn.execute("UPDATE sources SET last_ingested_at = %s WHERE id = %s", (at, source_id))

    # -- documents & chunks -----------------------------------------------------

    def replace_document(self, document: Document, chunks: Sequence[Chunk]) -> None:
        """See ``DocumentStore.replace_document``.

        Runs in one transaction: readers see either the old document with its
        old ACL or the new one, never a mix.
        """
        for c in chunks:
            if c.document_id != document.id or c.acl != document.acl:
                raise ValueError("chunk does not belong to document or ACL differs")
            if c.embedding is None or len(c.embedding) != self._dim:
                raise ValueError(f"chunk {c.id} has no embedding of dim {self._dim}")
        with self._conn() as conn, conn.transaction():
            conn.execute("DELETE FROM documents WHERE id = %s", (document.id,))
            conn.execute(
                """
                INSERT INTO documents (id, source_id, uri, title, media_type, content_hash,
                    source_modified_at, ingested_at, acl, metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    document.id,
                    document.source_id,
                    document.uri,
                    document.title,
                    document.media_type,
                    document.content_hash,
                    document.source_modified_at,
                    document.ingested_at,
                    list(document.acl),
                    json.dumps(document.metadata),
                ),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO chunks (id, document_id, source_id, source_uri, ordinal, text,
                        context, content_hash, location, ingested_at, source_modified_at,
                        acl, embedding)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector)
                    """,
                    [
                        (
                            c.id,
                            c.document_id,
                            c.source_id,
                            c.source_uri,
                            c.ordinal,
                            c.text,
                            c.context,
                            c.content_hash,
                            c.location.model_dump_json(),
                            c.ingested_at,
                            c.source_modified_at,
                            list(c.acl),
                            _vec_literal(c.embedding or []),
                        )
                        for c in chunks
                    ],
                )

    def remove_documents_not_in(self, source_id: str, keep_uris: Sequence[str]) -> int:
        """See ``DocumentStore.remove_documents_not_in``."""
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM documents WHERE source_id = %s AND NOT (uri = ANY(%s))",
                (source_id, list(keep_uris)),
            )
            return cur.rowcount

    def list_documents(self, source_id: str) -> list[Document]:
        """See ``DocumentStore.list_documents``."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM documents WHERE source_id = %s ORDER BY uri", (source_id,)
            ).fetchall()
        return [Document.model_validate({**r, "acl": tuple(r["acl"])}) for r in rows]

    def list_chunks(self, document_id: str) -> list[Chunk]:
        """See ``DocumentStore.list_chunks``."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, document_id, source_id, source_uri, ordinal, text, context, "
                "content_hash, location, ingested_at, source_modified_at, acl "
                "FROM chunks WHERE document_id = %s ORDER BY ordinal",
                (document_id,),
            ).fetchall()
        return [
            Chunk.model_validate(
                {**r, "acl": tuple(r["acl"]), "location": Location.model_validate(r["location"])}
            )
            for r in rows
        ]


def _vec_literal(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"
