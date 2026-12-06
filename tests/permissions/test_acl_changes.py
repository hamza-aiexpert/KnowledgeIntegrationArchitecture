"""ACL changes take effect on re-ingest, observed through search AND get_document.

Each scenario: ingest, check access, change the source (manifest edit, file move,
manifest deletion), re-ingest, check access again.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from conftest import pooled
from open_context.core.config import ChunkingConfig, RetrievalConfig
from open_context.core.connectors.folder import FolderConnector
from open_context.core.embeddings import FakeEmbedder
from open_context.core.identity import IdentityDirectory
from open_context.core.ingest.pipeline import IngestPipeline, document_id
from open_context.core.models import SourceInfo
from open_context.core.parsers import ParserRegistry
from open_context.core.policy import PrincipalOverlapPolicy
from open_context.core.retrieval.documents import PgDocumentReader
from open_context.core.retrieval.hybrid import HybridRetriever
from open_context.core.store.pg_store import PgStore

pytestmark = pytest.mark.integration
REPO = Path(__file__).resolve().parents[2]
SRC = SourceInfo(id="company-docs", kind="folder", stale_after_days=365)
USERS = IdentityDirectory.from_yaml(REPO / "sample_data" / "users.yaml")


class Env:
    def __init__(self, db_url: str, docs: Path) -> None:
        emb = FakeEmbedder(384)
        self.docs = docs
        self.store = PgStore(db_url, emb.model_id, emb.dim)
        self.store.ensure_schema()
        self.pipe = IngestPipeline(self.store, emb, ParserRegistry.default(), ChunkingConfig())
        self.retriever = HybridRetriever(pooled(db_url), emb, RetrievalConfig())
        self.reader = PgDocumentReader(pooled(db_url))
        self.ingest()

    def ingest(self) -> None:
        report = self.pipe.run(FolderConnector(SRC.id, self.docs), SRC)
        assert report.errors == []

    def can_find(self, user: str, query: str, rel: str) -> bool:
        p = PrincipalOverlapPolicy().principals_for(USERS.resolve(user))
        uris = {h.citation.source_uri for h in self.retriever.search(query, p, 20).hits}
        return f"file://company-docs/{rel}" in uris

    def can_read(self, user: str, rel: str) -> bool:
        p = PrincipalOverlapPolicy().principals_for(USERS.resolve(user))
        return (
            self.reader.get_document(document_id(SRC.id, f"file://company-docs/{rel}"), p)
            is not None
        )

    def access(self, user: str, query: str, rel: str) -> tuple[bool, bool]:
        return self.can_find(user, query, rel), self.can_read(user, rel)


POSTMORTEM = "engineering/incident_postmortem_2026_09.md"
PM_Q = "OC-CANARY-POSTMORTEM-ENG postmortem outage"


@pytest.fixture
def env(db_url: str, text_docs: Path) -> Env:
    return Env(db_url, text_docs)


def test_tightening_a_file_acl_revokes_access(env: Env) -> None:
    assert env.access("carol", PM_Q, POSTMORTEM) == (True, True)
    (env.docs / "engineering" / "_acl.yaml").write_text(
        "default: [group:engineering]\n"
        "files:\n  onboarding_checklist.txt: [group:engineering, group:contractors]\n",
        encoding="utf-8",
    )
    env.ingest()
    assert env.access("carol", PM_Q, POSTMORTEM) == (False, False)
    assert env.access("alice", PM_Q, POSTMORTEM) == (True, True)


def test_loosening_a_file_acl_grants_access(env: Env) -> None:
    assert env.access("dave", PM_Q, POSTMORTEM) == (False, False)
    (env.docs / "engineering" / "_acl.yaml").write_text(
        "default: [group:engineering]\n"
        "files:\n"
        "  incident_postmortem_2026_09.md:\n"
        "    [group:engineering, group:executives, group:contractors]\n"
        "  onboarding_checklist.txt: [group:engineering, group:contractors]\n",
        encoding="utf-8",
    )
    env.ingest()
    assert env.access("dave", PM_Q, POSTMORTEM) == (True, True)


def test_moving_a_file_into_a_restricted_folder(env: Env) -> None:
    q = "Halcyon Robotics company overview Kestrel founded Rotterdam"
    assert env.access("dave", q, "public/company_overview.md") == (True, True)
    shutil.move(
        env.docs / "public" / "company_overview.md", env.docs / "exec" / "company_overview.md"
    )
    env.ingest()
    # old location is gone for everyone, new location is executives-only
    assert env.access("carol", q, "public/company_overview.md") == (False, False)
    assert env.access("dave", q, "exec/company_overview.md") == (False, False)
    assert env.access("carol", q, "exec/company_overview.md") == (True, True)


def test_deleting_a_manifest_fails_closed(env: Env) -> None:
    q = "OC-CANARY-HR-INVESTIGATIONS investigation"
    assert env.access("bob", q, "hr/open_investigations.txt") == (True, True)
    (env.docs / "hr" / "_acl.yaml").unlink()
    env.ingest()
    for user in ("alice", "bob", "carol", "dave"):
        assert env.access(user, q, "hr/open_investigations.txt") == (False, False), user


def test_group_membership_is_resolved_server_side_only() -> None:
    """A caller cannot add groups: principals come only from the directory."""
    ident = USERS.resolve("dave")
    assert PrincipalOverlapPolicy().principals_for(ident) == ("user:dave", "group:contractors")
    assert not PrincipalOverlapPolicy().can_read(ident, ("group:executives",))
    assert PrincipalOverlapPolicy().can_read(ident, ("group:contractors", "group:hr"))
    assert not PrincipalOverlapPolicy().can_read(ident, ())
