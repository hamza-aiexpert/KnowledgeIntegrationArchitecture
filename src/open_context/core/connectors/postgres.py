"""Read-only PostgreSQL source connector.

For each configured table it yields:

* one **schema document** (unless ``describe: false``): the table comment and
  the selected columns with their types and comments;
* one **row document** per selected row: ``column: value`` lines, cited as
  ``table <schema.table>, row <key>``.

Safety rules:

* Read-only: the whole snapshot runs in one ``READ ONLY``, ``REPEATABLE READ``
  transaction with a statement timeout. Use a SELECT-only role as well.
* Column allow-list: only configured columns are ever selected. Identifiers are
  validated in config and quoted with ``psycopg.sql``; values are parameters.
* ACL per table, default deny. The schema document has the table's ACL, since
  column names can be sensitive too.
* Fail closed: a missing table or column raises before anything is yielded for
  that table, which aborts the ingest run (nothing is removed or replaced).
* The connection string comes from the environment and is never logged.

Freshness: a row's ``modified_column`` gives ``source_modified_at``. Without one
(and for schema documents) the time is "observed": the snapshot time of the
first ingest that saw the current content.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from open_context.core.config import PgTableConfig, PostgresSourceConfig
from open_context.core.models import Location, RawDocument, Section

log = logging.getLogger(__name__)

ROW_MEDIA_TYPE = "text/x-postgres-row"
SCHEMA_MEDIA_TYPE = "text/x-postgres-schema"
_TEMPLATE_FIELD_RE = re.compile(r"\{([^{}]*)\}")

Connect = Callable[[str], psycopg.Connection[Any]]


class PostgresSourceError(RuntimeError):
    """The source database does not match the configuration (or is unreachable)."""


def render_value(value: Any) -> str | None:
    """Text for one column value; None means "omit this column for this row"."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date | time | Decimal):
        return str(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return "[binary data not ingested]"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return str(value)


def row_key(table: PgTableConfig, row: Mapping[str, Any]) -> str:
    """Stable, human-readable key, e.g. ``sku=KES-K2`` or ``a=1,b=2``."""
    return ",".join(f"{k}={render_value(row[k]) or ''}" for k in table.key)


def render_title(table: PgTableConfig, row: Mapping[str, Any], key: str) -> str:
    """Title from the table's template, or ``<schema.table> <key>``."""
    if not table.title:
        return f"{table.name} {key}"
    return _TEMPLATE_FIELD_RE.sub(lambda m: render_value(row[m.group(1)]) or "", table.title)


def render_row(table: PgTableConfig, row: Mapping[str, Any]) -> str:
    """``column: value`` lines for the selected columns (nulls omitted)."""
    lines = [f"Table {table.name}"]
    for col in table.selected_columns:
        text = render_value(row[col])
        if text is not None:
            lines.append(f"{col}: {text}")
    return "\n".join(lines)


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, time(), tzinfo=UTC)
    return None


class PostgresConnector:
    """Yields schema and row documents for the configured tables."""

    def __init__(
        self,
        config: PostgresSourceConfig,
        dsn: str,
        connect: Connect | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not dsn:
            raise PostgresSourceError(f"{config.id}: empty connection string")
        self._cfg = config
        self._dsn = dsn
        self._connect: Connect = connect or (lambda dsn: psycopg.connect(dsn))
        self._clock = clock

    @property
    def source_id(self) -> str:
        """See ``Connector.source_id``."""
        return self._cfg.id

    @contextmanager
    def snapshot(self) -> Iterator[psycopg.Connection[Any]]:
        """A connection inside one read-only, repeatable-read transaction."""
        try:
            conn = self._connect(self._dsn)
        except psycopg.Error as e:
            # The driver message may echo connection parameters: keep only the class.
            raise PostgresSourceError(
                f"{self._cfg.id}: cannot connect ({type(e).__name__})"
            ) from None
        try:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(self._cfg.statement_timeout_ms),),
                )
                yield conn
        finally:
            conn.close()

    def _uri(self, table: PgTableConfig, key: str | None = None) -> str:
        base = f"postgres://{self._cfg.id}/{table.name}"
        return base if key is None else f"{base}/{quote(key, safe='=,')}"

    def _columns(
        self, conn: psycopg.Connection[Any], table: PgTableConfig
    ) -> tuple[str | None, dict[str, tuple[str, str | None]]]:
        """(table comment, {column: (type, comment)}); raises if the table is missing."""
        ident = sql.Identifier(table.schema_name, table.table_name).as_string(conn)
        found = conn.execute(
            "SELECT c.oid, obj_description(c.oid, 'pg_class') "
            "FROM pg_class c WHERE c.oid = to_regclass(%s)",
            (ident,),
        ).fetchone()
        if found is None:
            raise PostgresSourceError(f"{self._cfg.id}: table {table.name} not found")
        oid, comment = found
        rows = conn.execute(
            "SELECT attname, format_type(atttypid, atttypmod), col_description(attrelid, attnum) "
            "FROM pg_attribute WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped "
            "ORDER BY attnum",
            (oid,),
        ).fetchall()
        return comment, {name: (typ, desc) for name, typ, desc in rows}

    def _schema_document(
        self,
        table: PgTableConfig,
        comment: str | None,
        columns: dict[str, tuple[str, str | None]],
        now: datetime,
    ) -> RawDocument:
        lines = [f"Table {table.name}"]
        if comment:
            lines.append(f"Description: {comment}")
        lines.append(f"Primary key: {', '.join(table.key)}")
        lines.append("Columns:")
        for col in table.selected_columns:
            typ, desc = columns[col]
            lines.append(f"- {col} ({typ})" + (f": {desc}" if desc else ""))
        return RawDocument(
            uri=self._uri(table),
            title=f"{table.name} (table schema)",
            media_type=SCHEMA_MEDIA_TYPE,
            modified_at=now,
            modified_at_basis="observed",
            acl=table.acl,
            sections=[Section(text="\n".join(lines), location=Location(table=table.name))],
            metadata={"table": table.name, "columns": table.selected_columns},
        )

    def _rows(
        self, conn: psycopg.Connection[Any], table: PgTableConfig, now: datetime
    ) -> Iterator[RawDocument]:
        cols = table.selected_columns
        if table.modified_column and table.modified_column not in cols:
            cols = [*cols, table.modified_column]
        where: sql.Composable = sql.SQL("")
        params: list[Any] = []
        if table.where_equals:
            where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
                sql.SQL("{} = %s").format(sql.Identifier(c)) for c in table.where_equals
            )
            params = list(table.where_equals.values())
        query = sql.SQL("SELECT {cols} FROM {tbl}{where} ORDER BY {keys} LIMIT %s").format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            tbl=sql.Identifier(table.schema_name, table.table_name),
            where=where,
            keys=sql.SQL(", ").join(sql.Identifier(k) for k in table.key),
        )
        params.append(table.row_limit + 1)
        count = 0
        with conn.cursor(name="oc_rows", row_factory=dict_row) as cur:
            cur.execute(query, params)
            for row in cur:
                count += 1
                if count > table.row_limit:
                    log.warning(
                        "%s: %s has more than %d selected rows; ingesting the first %d",
                        self._cfg.id,
                        table.name,
                        table.row_limit,
                        table.row_limit,
                    )
                    break
                key = row_key(table, row)
                modified = _as_utc(row[table.modified_column]) if table.modified_column else None
                yield RawDocument(
                    uri=self._uri(table, key),
                    title=render_title(table, row, key),
                    media_type=ROW_MEDIA_TYPE,
                    modified_at=modified or now,
                    modified_at_basis="source" if modified else "observed",
                    acl=table.acl,
                    sections=[
                        Section(
                            text=render_row(table, row),
                            location=Location(table=table.name, row_key=key),
                        )
                    ],
                    # The rendered values of the selected columns only (the same
                    # values as the text); the knowledge graph is built from them.
                    metadata={
                        "table": table.name,
                        "row_key": key,
                        "values": {
                            c: v
                            for c in table.selected_columns
                            if (v := render_value(row[c])) is not None
                        },
                    },
                )

    def iter_documents(self) -> Iterator[RawDocument]:
        """See ``Connector.iter_documents``."""
        now = self._clock()
        with self.snapshot() as conn:
            for table in self._cfg.tables:
                comment, columns = self._columns(conn, table)
                needed = set(table.selected_columns) | set(table.where_equals)
                if table.modified_column:
                    needed.add(table.modified_column)
                if missing := sorted(needed - columns.keys()):
                    raise PostgresSourceError(
                        f"{self._cfg.id}: {table.name} has no column(s) {missing}"
                    )
                if not table.acl:
                    log.warning("%s: no ACL for %s: visible to nobody", self._cfg.id, table.name)
                if table.describe:
                    yield self._schema_document(table, comment, columns, now)
                yield from self._rows(conn, table, now)
