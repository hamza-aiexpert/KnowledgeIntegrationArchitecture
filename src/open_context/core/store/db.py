"""Pooled database access shared by the core's query components."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    """A small wrapper around a psycopg connection pool (rows as dicts)."""

    def __init__(self, url: str, min_size: int = 1, max_size: int = 10) -> None:
        if not url:
            raise ValueError("database url is empty (set OC_DATABASE_URL)")
        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] = ConnectionPool(
            url,
            kwargs={"row_factory": dict_row},
            min_size=min_size,
            max_size=max_size,
            open=True,
            name="open-context",
        )

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """Borrow a connection. Commits on clean exit, rolls back on error."""
        with self._pool.connection() as conn:
            yield conn

    def close(self) -> None:
        """Close the pool (idempotent)."""
        self._pool.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
