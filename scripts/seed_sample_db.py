"""Create the sample operations database and its read-only role.

Usage:  uv run python scripts/seed_sample_db.py

Connects with an admin URL (``--admin-url``, default ``OC_DATABASE_URL``),
creates the database ``oc_sample_ops`` if missing, applies
``sample_data/postgres/seed.sql`` (idempotent), and creates or updates the role
``oc_reader`` that may only CONNECT and SELECT. The password comes from
``OC_SAMPLE_READER_PASSWORD`` (default ``oc-reader-dev``, demo only).

The Postgres connector then reads the database as ``oc_reader`` through
``OC_SAMPLE_PG_URL``, inside a read-only transaction.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

REPO = Path(__file__).resolve().parent.parent
SEED_SQL = REPO / "sample_data" / "postgres" / "seed.sql"
DEFAULT_DB = "oc_sample_ops"
DEFAULT_ROLE = "oc_reader"
SCHEMAS = ("catalog", "sales")


def with_db(url: str, dbname: str) -> str:
    """``url`` pointing at database ``dbname`` instead."""
    base, _, query = url.partition("?")
    return f"{base.rsplit('/', 1)[0]}/{dbname}" + (f"?{query}" if query else "")


def ensure_database(admin_url: str, dbname: str) -> None:
    """Create ``dbname`` if it does not exist."""
    with psycopg.connect(admin_url, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


def apply_seed(db_url: str) -> None:
    """Apply the sample seed SQL (drops and recreates the sample schemas)."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(SEED_SQL.read_text(encoding="utf-8"))  # type: ignore[arg-type]


def grant_reader(db_url: str, dbname: str, role: str, password: str) -> None:
    """Create or update a LOGIN role with CONNECT + SELECT only."""
    ident = sql.Identifier(role)
    with psycopg.connect(db_url, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        verb = sql.SQL("ALTER") if exists else sql.SQL("CREATE")
        conn.execute(
            sql.SQL("{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                verb, ident, sql.Literal(password)
            )
        )
        conn.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(dbname))
        )
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(dbname), ident)
        )
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        for schema in SCHEMAS:
            s = sql.Identifier(schema)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(s, ident))
            conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(s, ident))
        conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(ident))


def seed(admin_url: str, dbname: str, role: str, password: str) -> str:
    """Create, seed and grant. Returns the admin URL of the sample database."""
    ensure_database(admin_url, dbname)
    db_url = with_db(admin_url, dbname)
    apply_seed(db_url)
    grant_reader(db_url, dbname, role, password)
    return db_url


def main() -> int:
    """CLI entry point."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--admin-url", default=os.environ.get("OC_DATABASE_URL"))
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--role", default=DEFAULT_ROLE)
    args = ap.parse_args()
    if not args.admin_url:
        print("set OC_DATABASE_URL or pass --admin-url", file=sys.stderr)
        return 2
    password = os.environ.get("OC_SAMPLE_READER_PASSWORD", "oc-reader-dev")
    seed(args.admin_url, args.db, args.role, password)
    print(f"sample database {args.db!r} ready; read-only role {args.role!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
