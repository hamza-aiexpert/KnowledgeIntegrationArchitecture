"""Shared fixtures.

Integration tests need ``OC_TEST_DATABASE_URL`` pointing at a PostgreSQL server
with pgvector (e.g. the compose ``db`` service). Each test gets a fresh,
throwaway database that is dropped afterwards. Without the variable those tests
are skipped with a clear reason; CI always sets it.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql
from psycopg.conninfo import make_conninfo

from open_context.core.config import Settings
from open_context.core.connectors import build_connector, source_info
from open_context.core.embeddings import build_embedder
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.parsers import ParserRegistry
from open_context.core.service import ContextService
from open_context.core.store.db import Database
from open_context.core.store.pg_store import PgStore

# TestClient sends "Host: testserver" and the MCP tests call "http://api"; production
# allows only local hosts plus OC_ALLOWED_HOSTS.
os.environ.setdefault("OC_ALLOWED_HOSTS", "testserver,api")

REPO = Path(__file__).resolve().parent.parent
SAMPLE_DOCS = REPO / "sample_data" / "docs"
SAMPLE_CONFIG = REPO / "config" / "open_context.yaml"
sys.path.insert(0, str(REPO / "scripts"))
import seed_sample_db  # noqa: E402  (scripts/ is not a package)

_POOLS: dict[str, Database] = {}


def pooled(url: str) -> Database:
    """A connection pool for ``url``, closed automatically before the DB is dropped."""
    if url not in _POOLS:
        _POOLS[url] = Database(url, min_size=1, max_size=4)
    return _POOLS[url]


def _with_db(url: str, dbname: str) -> str:
    base, _, query = url.partition("?")
    head = base.rsplit("/", 1)[0]
    return f"{head}/{dbname}" + (f"?{query}" if query else "")


@contextmanager
def fresh_database() -> Iterator[str]:
    """Create a throwaway database and yield its URL; drop it afterwards."""
    admin_url = os.environ.get("OC_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("OC_TEST_DATABASE_URL not set (see README: running tests)")
    name = f"oc_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _with_db(admin_url, name)
    try:
        yield url
    finally:
        if (pool := _POOLS.pop(url, None)) is not None:
            pool.close()
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def db_url() -> Iterator[str]:
    """URL of a fresh, empty database for one test."""
    with fresh_database() as url:
        yield url


@pytest.fixture(scope="module")
def module_db_url() -> Iterator[str]:
    """URL of a fresh database shared by one test module (read-only suites)."""
    with fresh_database() as url:
        yield url


class SamplePg:
    """A seeded sample operations DB: admin URL and a SELECT-only reader DSN."""

    def __init__(self, admin_url: str, reader_dsn: str, role: str) -> None:
        self.admin_url = admin_url
        self.reader_dsn = reader_dsn
        self.role = role

    def reseed(self) -> None:
        """Restore the seed data (and the reader's grants)."""
        dbname = self.admin_url.rsplit("/", 1)[1].split("?")[0]
        seed_sample_db.apply_seed(self.admin_url)
        seed_sample_db.grant_reader(self.admin_url, dbname, self.role, "test-reader-pw")


@contextmanager
def sample_pg_database() -> Iterator[SamplePg]:
    """Fresh DB with sample_data/postgres/seed.sql and a throwaway read-only role."""
    role = f"oc_test_reader_{uuid.uuid4().hex[:10]}"
    with fresh_database() as url:
        dbname = url.rsplit("/", 1)[1].split("?")[0]
        seed_sample_db.apply_seed(url)
        seed_sample_db.grant_reader(url, dbname, role, "test-reader-pw")
        reader = make_conninfo(url, user=role, password="test-reader-pw")
        try:
            yield SamplePg(url, reader, role)
        finally:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
    with psycopg.connect(os.environ["OC_TEST_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@pytest.fixture
def sample_pg() -> Iterator[SamplePg]:
    """A seeded sample operations DB for one test."""
    with sample_pg_database() as pg:
        yield pg


@pytest.fixture(scope="module")
def module_sample_pg() -> Iterator[SamplePg]:
    """A seeded sample operations DB shared by one test module (read-only suites)."""
    with sample_pg_database() as pg:
        yield pg


def sample_pg_source(dsn_env: str = "OC_TEST_SAMPLE_PG_URL") -> dict[str, object]:
    """The ``ops-db`` source exactly as configured in config/open_context.yaml."""
    cfg = yaml.safe_load(SAMPLE_CONFIG.read_text("utf-8"))
    (src,) = [s for s in cfg["sources"] if s["id"] == "ops-db"]
    return {**src, "dsn_env": dsn_env}


def two_source_settings(db_url: str, docs: Path, pg_source: dict[str, object]) -> Settings:
    """Settings with the folder docs and a Postgres source (fake embedder)."""
    return Settings.model_validate(
        {
            "database": {"url": db_url},
            "embedding": {"provider": "fake", "dim": 384},
            "identity": {"directory": str(SAMPLE_DOCS.parent / "users.yaml")},
            "admin": {"backup_dir": str(docs.parent / "acl_backups")},
            "sources": [
                {"id": "company-docs", "kind": "folder", "path": str(docs)},
                pg_source,
            ],
        }
    )


def ingest_all(settings: Settings) -> None:
    """Ingest every configured source; assert no errors."""
    emb = build_embedder(settings.embedding)
    store = PgStore(settings.database.url, emb.model_id, emb.dim)
    store.ensure_schema()
    pipe = IngestPipeline(store, emb, ParserRegistry.default(), settings.chunking)
    for cfg in settings.sources:
        assert pipe.run(build_connector(cfg), source_info(settings, cfg)).errors == []


def apply_sample_mtimes(docs: Path) -> None:
    """Set file times from sample_data/modified_dates.yaml (git checkouts reset them)."""
    spec = yaml.safe_load((SAMPLE_DOCS.parent / "modified_dates.yaml").read_text("utf-8"))
    overrides = {k: int(v) for k, v in (spec.get("files") or {}).items()}
    now = time.time()
    for f in docs.rglob("*"):
        if f.is_file() and f.name != "_acl.yaml":
            days = overrides.get(f.relative_to(docs).as_posix(), int(spec["default_days_ago"]))
            os.utime(f, (now - days * 86400, now - days * 86400))


def copy_text_docs(dest: Path) -> Path:
    """Copy the sample docs (text formats only: fast, no Docling) with sample mtimes."""
    # facilities/ is the hands-on folder for trying new data (docs/sample_data.md);
    # it is left out so the fixture's expected counts stay fixed.
    shutil.copytree(
        SAMPLE_DOCS, dest, ignore=shutil.ignore_patterns("*.pdf", "*.docx", "*.xlsx", "facilities")
    )
    apply_sample_mtimes(dest)
    return dest


@pytest.fixture
def text_docs(tmp_path: Path) -> Path:
    """A writable copy of the text-format sample docs for one test."""
    return copy_text_docs(tmp_path / "docs")


@pytest.fixture(scope="module")
def module_text_docs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the text-format sample docs shared by one test module."""
    return copy_text_docs(tmp_path_factory.mktemp("docs") / "docs")


def ingested_settings(db_url: str, docs: Path) -> Settings:
    """Settings for a test DB (fake embedder), with the sample docs ingested."""
    settings = Settings.model_validate(
        {
            "database": {"url": db_url},
            "embedding": {"provider": "fake", "dim": 384},
            "identity": {"directory": str(SAMPLE_DOCS.parent / "users.yaml")},
            "admin": {"backup_dir": str(docs.parent / "acl_backups")},
            "sources": [
                {"id": "company-docs", "kind": "folder", "path": str(docs), "stale_after_days": 365}
            ],
        }
    )
    emb = build_embedder(settings.embedding)
    store = PgStore(db_url, emb.model_id, emb.dim)
    store.ensure_schema()
    pipeline = IngestPipeline(store, emb, ParserRegistry.default(), settings.chunking)
    for cfg in settings.sources:
        report = pipeline.run(build_connector(cfg), source_info(settings, cfg))
        assert report.errors == []
    return settings


@pytest.fixture
def settings(db_url: str, text_docs: Path) -> Settings:
    """Test settings with the text sample docs ingested into a fresh DB."""
    return ingested_settings(db_url, text_docs)


@pytest.fixture
def service(settings: Settings) -> Iterator[ContextService]:
    """A ContextService over the ingested test DB (pool closed afterwards)."""
    svc = ContextService.from_settings(settings)
    try:
        yield svc
    finally:
        svc.close()


# -- LLM fakes (answer generation) -------------------------------------------------


class EchoLLM:
    """A worst-case model: repeats its whole input back, citing passage 1.

    Whatever it was sent therefore also appears in the answer, so checking the
    answer checks the prompt too. Every call is recorded.
    """

    model_id = "fake:echo"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return f"From the passages [1]: {user}"


class ScriptedLLM:
    """Returns a fixed reply, or raises ``error`` if set."""

    model_id = "fake:scripted"

    def __init__(self, reply: str = "", error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if self.error is not None:
            raise self.error
        return self.reply


@pytest.fixture
def echo_llm() -> EchoLLM:
    return EchoLLM()


@pytest.fixture
def answer_service(settings: Settings, echo_llm: EchoLLM) -> Iterator[ContextService]:
    """A ContextService over the ingested test DB whose LLM is ``echo_llm``."""
    svc = ContextService.from_settings(settings, llm=echo_llm)
    try:
        yield svc
    finally:
        svc.close()
