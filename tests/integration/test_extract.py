"""Entities found in documents by the local LLM (D61)."""

from __future__ import annotations

import json
from pathlib import Path

import psycopg
import pytest

from conftest import (
    SAMPLE_DOCS,
    SamplePg,
    copy_text_docs,
    ingest_all,
    sample_pg_source,
    two_source_settings,
)
from open_context.core.config import ExtractionConfig, Settings
from open_context.core.graph.extract import (
    extractable_types,
    parse_entities,
    run_extraction,
    table_types,
    vocab_key,
)
from open_context.core.ingest.runner import IngestRunner
from open_context.core.ontology import Ontology, load_ontology
from open_context.core.service import ContextService, NotFoundError

ONTOLOGY = """
types:
  Product: {}
  Designer:
    description: A designer on the team.
    properties:
      specialty: {datatype: string}
      level: {datatype: string, enum: [junior, senior, lead]}
      years: {datatype: integer}
  Project:
    properties:
      title: {datatype: string}
relations:
  works_on: {domain: Designer, range: Project, cardinality: many}
  made_by: {domain: Product, range: Designer}
mappings: []
"""

OPEN_DOC = """# Design team

Ayesha Khan is a senior UX designer. She works on the Kestrel App project.
"""
SECRET_DOC = """# Design leadership

Omar Farooq leads industrial design and works on the Kestrel App project.
"""


def _onto() -> Ontology:
    import yaml

    return Ontology.model_validate(yaml.safe_load(ONTOLOGY))


# -- parsing the reply (no database) ---------------------------------------------------


def test_extractable_types_and_table_types() -> None:
    onto = Ontology.model_validate(
        {
            "types": {"Product": {}, "Designer": {}},
            "mappings": [
                {
                    "source": "ops-db",
                    "table": "catalog.products",
                    "entity": {"type": "Product", "key": "{sku}", "label": "{name}"},
                }
            ],
        }
    )
    assert extractable_types(onto, ExtractionConfig()) == ["Designer", "Product"]
    assert extractable_types(onto, ExtractionConfig(types=["Designer", "Nope"])) == ["Designer"]
    assert table_types(onto) == {"Product"}


def test_reply_is_checked_against_ontology_and_text() -> None:
    onto = _onto()
    types = ["Designer", "Project"]
    reply = json.dumps(
        {
            "entities": [
                {
                    "type": "Designer",
                    "name": "Ayesha  Khan",
                    "properties": {
                        "specialty": "UX",
                        "level": "senior",
                        "salary": "1",
                        "years": "x",
                    },
                    "relations": [
                        {"predicate": "works_on", "object": "kestrel app"},
                        {"predicate": "made_by", "object": "Kestrel App"},
                    ],
                },
                {"type": "Designer", "name": "Invented Person"},  # not in the text
                {"type": "Project", "name": "Ayesha Khan is a senior UX designer. She works"},
                {"type": "Product", "name": "Kestrel"},  # not extractable
                {"type": "Project", "name": "Kestrel App"},
                {"type": "Designer", "name": "Ayesha Khan"},  # duplicate
            ]
        }
    )
    found, notes = parse_entities("```json\n" + reply + "\n```", onto, types, OPEN_DOC, 30)
    assert [(e["type"], e["name"]) for e in found] == [
        ("Designer", "Ayesha Khan"),
        ("Project", "Kestrel App"),
    ]
    ayesha = found[0]
    assert ayesha["properties"] == {"specialty": "UX", "level": "senior"}
    assert ayesha["relations"] == [
        {"predicate": "works_on", "object_type": "Project", "object": "Kestrel App"}
    ]
    assert len(notes) >= 5

    bad = {"type": "Designer", "name": "Ayesha Khan", "properties": {"level": "boss"}}
    bad_enum = json.dumps({"entities": [bad]})
    found, _ = parse_entities(bad_enum, onto, types, OPEN_DOC, 30)
    assert found[0]["properties"] == {}
    with pytest.raises(ValueError):
        parse_entities("I could not find any.", onto, types, OPEN_DOC, 30)
    many = {
        "entities": [
            {"type": "Project", "name": "Kestrel App"},
            {"type": "Designer", "name": "Ayesha Khan"},
        ]
    }
    assert len(parse_entities(json.dumps(many), onto, types, OPEN_DOC, 1)[0]) == 1


def test_relation_objects_named_in_the_text_are_added() -> None:
    """A relation object the model did not list is added if the text names it;
    property values that the text does not contain are dropped."""
    item = {
        "type": "Designer",
        "name": "Ayesha Khan",
        "properties": {"specialty": "UX", "years": 0},
        "relations": [
            {"predicate": "works_on", "object": "Kestrel App"},
            {"predicate": "works_on", "object": "Made Up Project"},
        ],
    }
    found, _ = parse_entities(
        json.dumps({"entities": [item]}), _onto(), ["Designer", "Project"], OPEN_DOC, 30
    )
    assert [(e["type"], e["name"]) for e in found] == [
        ("Designer", "Ayesha Khan"),
        ("Project", "Kestrel App"),
    ]
    assert found[0]["properties"] == {"specialty": "UX"}
    assert [r["object"] for r in found[0]["relations"]] == ["Kestrel App"]


def test_vocab_key_changes_with_the_vocabulary() -> None:
    onto = _onto()
    a = vocab_key(onto, ["Designer", "Project"])
    assert a == vocab_key(_onto(), ["Designer", "Project"])
    assert a != vocab_key(onto, ["Designer"])


# -- with a database ---------------------------------------------------------------------


class _FakeLLM:
    """Answers from the document text: who is named in it."""

    model_id = "fake:extractor"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        text = json.loads(user)["document"]["text"]
        entities = []
        for name, level in (("Ayesha Khan", "senior"), ("Omar Farooq", "lead")):
            if name in text:
                entities.append(
                    {
                        "type": "Designer",
                        "name": name,
                        "properties": {"level": level},
                        "relations": [{"predicate": "works_on", "object": "Kestrel App"}],
                    }
                )
        if entities:
            entities.append({"type": "Project", "name": "Kestrel App"})
        return json.dumps({"entities": entities})


@pytest.fixture
def setup(db_url: str, tmp_path: Path) -> Settings:
    docs = tmp_path / "docs"
    (docs / "design").mkdir(parents=True)
    (docs / "design" / "_acl.yaml").write_text("default: [group:all-staff]\n", "utf-8")
    (docs / "design" / "team.md").write_text(OPEN_DOC, "utf-8")
    (docs / "leads").mkdir()
    (docs / "leads" / "_acl.yaml").write_text("default: [group:executives]\n", "utf-8")
    (docs / "leads" / "leads.md").write_text(SECRET_DOC, "utf-8")
    onto = tmp_path / "ontology.yaml"
    onto.write_text(ONTOLOGY, "utf-8")
    settings = Settings.model_validate(
        {
            "database": {"url": db_url},
            "embedding": {"provider": "fake", "dim": 384},
            "identity": {"directory": str(SAMPLE_DOCS.parent / "users.yaml")},
            "admin": {"backup_dir": str(tmp_path / "acl_backups")},
            "graph": {"ontology": str(onto), "extraction": {"enabled": True}},
            "sources": [{"id": "company-docs", "kind": "folder", "path": str(docs)}],
        }
    )
    runner = IngestRunner(settings)
    with runner.lock():
        assert all(r.ok for r in runner.ingest(settings.sources))
    return settings


def _extract_and_build(settings: Settings, llm: _FakeLLM) -> None:
    assert settings.graph.ontology is not None
    onto = load_ontology(settings.graph.ontology, settings)
    report = run_extraction(settings.database.url, onto, settings.graph.extraction, llm)
    assert report.errors == []
    IngestRunner(settings).build_graph()


def test_extracted_entities_follow_the_document_acl(setup: Settings) -> None:
    settings = setup
    llm = _FakeLLM()
    _extract_and_build(settings, llm)
    assert llm.calls == 2

    svc = ContextService.from_settings(settings)
    try:
        alice = {e.label for e in svc.find_entities("alice", "a").entities}
        carol = {e.label for e in svc.find_entities("carol", "a").entities}
        assert "Ayesha Khan" in alice and "Omar Farooq" not in alice
        assert {"Ayesha Khan", "Omar Farooq"} <= carol
        assert svc.find_entities("dave", "Khan").entities == []  # contractors: not all-staff

        omar = next(e for e in svc.find_entities("carol", "Omar").entities)
        with pytest.raises(NotFoundError):
            svc.get_entity("alice", omar.id)
        ayesha = next(e for e in svc.find_entities("alice", "Ayesha").entities)
        view = svc.get_entity("alice", ayesha.id)
        assert view.type == "Designer" and view.properties == {"level": "senior"}
        assert [s.title for s in view.sources] and len(view.sources) == 1
        # The project is named in both documents, so only callers who may read
        # both see it, and Alice sees no works_on relation to it.
        assert [r.predicate for r in view.relations] == []
        project = next(e for e in svc.find_entities("carol", "Kestrel App").entities)
        assert svc.find_entities("alice", "Kestrel App").entities == []
        assert len(svc.get_entity("carol", project.id).sources) == 2
        schema = {t.name for t in svc.graph_schema("alice").types}
        assert "Designer" in schema
    finally:
        svc.close()


def test_changed_or_deleted_documents_drop_their_entities(setup: Settings) -> None:
    settings = setup
    llm = _FakeLLM()
    _extract_and_build(settings, llm)

    # Nothing is due: a second run calls the model for no document.
    assert settings.graph.ontology is not None
    onto = load_ontology(settings.graph.ontology, settings)
    again = run_extraction(settings.database.url, onto, settings.graph.extraction, llm)
    assert again.documents == 0 and again.pending == 0 and llm.calls == 2

    docs = Path(settings.sources[0].path)  # type: ignore[attr-defined]
    (docs / "design" / "team.md").write_text("# Design team\n\nNo names here.\n", "utf-8")
    (docs / "leads" / "leads.md").unlink()
    runner = IngestRunner(settings)
    with runner.lock():
        runner.ingest(settings.sources)
    # Before re-extraction the stale result is ignored (content hash differs).
    runner.build_graph()
    svc = ContextService.from_settings(settings)
    try:
        assert svc.find_entities("carol", "Ayesha").entities == []
        assert svc.find_entities("carol", "Omar").entities == []
    finally:
        svc.close()
    _extract_and_build(settings, llm)
    with psycopg.connect(settings.database.url) as c:
        rows = c.execute("SELECT count(*) FROM graph_extractions").fetchone()
    assert rows is not None and rows[0] == 1  # the deleted document's row is gone


def test_watcher_extracts_and_rebuilds(setup: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from open_context.core.ingest.watch import SourceWatcher

    settings = setup
    llm = _FakeLLM()
    monkeypatch.setattr("open_context.core.ontology_propose.build_proposal_llm", lambda _s: llm)
    w = SourceWatcher(lambda: settings)
    result = w.poll()
    assert result.extraction_error is None
    assert result.extraction is not None and result.extraction.documents == 2
    assert result.graph is not None
    svc = ContextService.from_settings(settings)
    try:
        assert [e.label for e in svc.find_entities("alice", "Ayesha").entities] == ["Ayesha Khan"]
    finally:
        svc.close()


TABLE_ONTOLOGY = """
types:
  Product: {}
  Designer: {}
relations:
  designed: {domain: Designer, range: Product}
mappings:
  - source: ops-db
    table: catalog.products
    entity: {type: Product, key: "{sku}", label: "{name}"}
"""
TABLE_DOC = """# Casing work

Ayesha Khan designed the casing of the Kestrel K2. She also sketched the
Kestrel K9, a robot that does not exist in the catalogue.
"""


class _TableLLM:
    model_id = "fake:extractor"

    def complete(self, system: str, user: str) -> str:
        if "Ayesha Khan" not in json.loads(user)["document"]["text"]:
            return '{"entities": []}'
        designer = {
            "type": "Designer",
            "name": "Ayesha Khan",
            "relations": [
                {"predicate": "designed", "object": "Kestrel K2"},
                {"predicate": "designed", "object": "Kestrel K9"},
            ],
        }
        return json.dumps(
            {
                "entities": [
                    designer,
                    {"type": "Product", "name": "Kestrel K2"},
                    {"type": "Product", "name": "Kestrel K9"},
                ]
            }
        )


def test_documents_refer_to_row_entities_without_changing_them(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that matches a row-built entity links to it; it is never created or widened."""
    monkeypatch.setenv("OC_EXTRACT_PG", sample_pg.reader_dsn)
    docs = copy_text_docs(tmp_path / "docs")
    (docs / "design").mkdir()
    (docs / "design" / "_acl.yaml").write_text("default: [group:all-staff]\n", "utf-8")
    (docs / "design" / "casing.md").write_text(TABLE_DOC, "utf-8")
    settings = two_source_settings(db_url, docs, sample_pg_source("OC_EXTRACT_PG"))
    onto_path = tmp_path / "ontology.yaml"
    onto_path.write_text(TABLE_ONTOLOGY, "utf-8")
    settings.graph.ontology = onto_path
    settings.graph.extraction.enabled = True
    ingest_all(settings)
    onto = load_ontology(onto_path, settings)
    report = run_extraction(
        db_url,
        onto,
        settings.graph.extraction,
        _TableLLM(),
        limit=100,  # type: ignore[arg-type]
    )
    assert report.errors == [] and report.pending == 0
    IngestRunner(settings).build_graph()

    svc = ContextService.from_settings(settings)
    try:
        k2 = svc.get_entity("dave", "Product:KES-K2")  # contractors may read products
        assert len(k2.sources) == 1  # still only its row: the document was not added
        assert k2.relations == []  # the relation's document is staff-only
        assert svc.find_entities("carol", "Kestrel K9").entities == []  # never created
        alice_k2 = svc.get_entity("alice", "Product:KES-K2")
        assert [(r.predicate, r.direction, r.entity.label) for r in alice_k2.relations] == [
            ("designed", "in", "Ayesha Khan")
        ]
    finally:
        svc.close()
