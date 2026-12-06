"""Shared fixtures.

Integration tests need ``OC_TEST_DATABASE_URL`` pointing at a PostgreSQL server
with pgvector (e.g. the compose ``db`` service). Each test gets a fresh,
throwaway database that is dropped afterwards. Without the variable those tests
are skipped with a clear reason; CI always sets it.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql

REPO = Path(__file__).resolve().parent.parent
SAMPLE_DOCS = REPO / "sample_data" / "docs"


def _with_db(url: str, dbname: str) -> str:
    base, _, query = url.partition("?")
    head = base.rsplit("/", 1)[0]
    return f"{head}/{dbname}" + (f"?{query}" if query else "")


@pytest.fixture
def db_url() -> Iterator[str]:
    """URL of a fresh, empty database (dropped after the test)."""
    admin_url = os.environ.get("OC_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("OC_TEST_DATABASE_URL not set (see README: running tests)")
    name = f"oc_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield _with_db(admin_url, name)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def apply_sample_mtimes(docs: Path) -> None:
    """Set file times from sample_data/modified_dates.yaml (git checkouts reset them)."""
    spec = yaml.safe_load((SAMPLE_DOCS.parent / "modified_dates.yaml").read_text("utf-8"))
    overrides = {k: int(v) for k, v in (spec.get("files") or {}).items()}
    now = time.time()
    for f in docs.rglob("*"):
        if f.is_file() and f.name != "_acl.yaml":
            days = overrides.get(f.relative_to(docs).as_posix(), int(spec["default_days_ago"]))
            os.utime(f, (now - days * 86400, now - days * 86400))


@pytest.fixture
def text_docs(tmp_path: Path) -> Path:
    """A writable copy of the sample docs with only text formats (fast, no Docling)."""
    dest = tmp_path / "docs"
    shutil.copytree(SAMPLE_DOCS, dest, ignore=shutil.ignore_patterns("*.pdf", "*.docx"))
    apply_sample_mtimes(dest)
    return dest
