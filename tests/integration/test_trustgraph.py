"""TrustGraph as the extraction engine (D63), against a fake TrustGraph gateway."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
import yaml

from conftest import SAMPLE_DOCS
from open_context.core.config import Settings, TrustGraphConfig
from open_context.core.graph.trustgraph import (
    GRAPH_SOURCE,
    PROV_DERIVED,
    RDF_TYPE,
    RDFS_LABEL,
    TG_CONTAINS,
    TrustGraphClient,
    TrustGraphError,
    class_uri,
    collection_for,
    property_uri,
    relation_uri,
    run_trustgraph_extraction,
    tg_ontology,
    triples_to_reply,
)
from open_context.core.ingest.runner import IngestRunner
from open_context.core.ontology import Ontology, load_ontology
from open_context.core.service import ContextService

ONTOLOGY = """
types:
  Designer:
    description: A designer on the team.
    properties:
      level: {datatype: string, enum: [junior, senior, lead]}
      name: {datatype: string}
  Project:
    properties:
      name: {datatype: string}
relations:
  works_on: {domain: Designer, range: Project, cardinality: many}
mappings: []
"""

OPEN_DOC = "# Design team\n\nAyesha Khan is a senior UX designer. She works on Kestrel App.\n"
SECRET_DOC = "# Design leadership\n\nOmar Farooq leads industrial design.\n"


def _onto() -> Ontology:
    return Ontology.model_validate(yaml.safe_load(ONTOLOGY))


def i(v: str) -> dict[str, Any]:
    return {"t": "i", "i": v}


def lit(v: str) -> dict[str, Any]:
    return {"t": "l", "v": v}


# -- the ontology and the mapping back (no database) -------------------------------------


def test_ontology_definition_for_trustgraph() -> None:
    onto = _onto()
    doc = json.loads(tg_ontology(onto, ["Designer", "Project"]))
    nodes = {n["@id"]: n for n in doc["@graph"]}
    assert nodes[class_uri("Designer")]["@type"] == "owl:Class"
    works_on = nodes[relation_uri("works_on")]
    assert works_on["rdfs:domain"] == {"@id": class_uri("Designer")}
    assert works_on["rdfs:range"] == {"@id": class_uri("Project")}
    # "name" is on two types: each type gets its own property, named Type_prop.
    names = {
        n["@id"].split("#")[-1] for n in nodes.values() if n["@type"] == "owl:DatatypeProperty"
    }
    assert names == {"Designer_level", "Designer_name", "Project_name"}
    assert "senior" in nodes[property_uri("Designer", "level")]["rdfs:comment"]["@value"]


def test_collection_depends_only_on_the_set_of_readers() -> None:
    a = collection_for(["group:hr", "user:carol"])
    assert a == collection_for(["user:carol", "group:hr", "group:hr"])
    assert a != collection_for(["group:hr"])
    assert a.startswith("oc-acl-")


def test_triples_become_checked_entities() -> None:
    onto = _onto()
    ayesha, kestrel = "https://trustgraph.ai/x/ayesha", "https://trustgraph.ai/x/kestrel"
    triples = [
        (ayesha, RDF_TYPE, i(class_uri("Designer"))),
        (ayesha, RDFS_LABEL, lit("Ayesha Khan")),
        (ayesha, property_uri("Designer", "level"), lit("senior")),
        (ayesha, relation_uri("works_on"), i(kestrel)),
        (kestrel, RDF_TYPE, i(class_uri("Project"))),
        (kestrel, RDFS_LABEL, lit("Kestrel App")),
        ("https://trustgraph.ai/x/thing", RDFS_LABEL, lit("No type")),
    ]
    reply = json.loads(triples_to_reply(triples, onto, ["Designer", "Project"]))
    by_name = {e["name"]: e for e in reply["entities"]}
    assert set(by_name) == {"Ayesha Khan", "Kestrel App"}
    assert by_name["Ayesha Khan"]["properties"] == {"level": "senior"}
    assert by_name["Ayesha Khan"]["relations"] == [
        {"predicate": "works_on", "object": "Kestrel App"}
    ]


def test_documents_never_go_to_a_remote_trustgraph_by_default() -> None:
    with pytest.raises(TrustGraphError, match="loopback"):
        TrustGraphClient(TrustGraphConfig(url="http://10.0.0.5:8088"))
    TrustGraphClient(TrustGraphConfig(url="http://10.0.0.5:8088"), allow_remote=True).close()


# -- a fake gateway --------------------------------------------------------------------


class FakeTrustGraph:
    """Enough of the gateway: config, flows, collections, text-load, triples.

    Extraction is simulated from the text: every known name in it becomes an
    entity, plus one name that is NOT in the text (TrustGraph's model making
    something up), which our checks must drop.
    """

    NAMES: ClassVar[dict[str, str]] = {
        "Ayesha Khan": "Designer",
        "Omar Farooq": "Designer",
        "Kestrel App": "Project",
    }

    def __init__(self) -> None:
        self.flows: list[str] = []
        self.ontologies: dict[str, Any] = {}
        self.collections: set[str] = set()
        self.loaded: list[tuple[str, str, str]] = []  # collection, doc uri, text
        self.store: dict[str, list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]]] = {}
        self.headers: list[str] = []
        self.library: dict[str, str] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.headers.append(request.headers.get("authorization", ""))
        body = json.loads(request.content)
        path = request.url.path.removeprefix("/api/v1/")
        if path == "config":
            for v in body["values"]:
                self.ontologies[v["key"]] = json.loads(v["value"])  # JSON-LD
            return httpx.Response(200, json={})
        if path == "flow":
            if body["operation"] == "list-flows":
                return httpx.Response(200, json={"flow-ids": self.flows})
            assert body["blueprint-name"] == "ontology"
            self.flows.append(body["flow-id"])
            return httpx.Response(200, json={})
        if path == "collection-management":
            self.collections.add(body["collection"])
            return httpx.Response(200, json={})
        if path == "librarian":
            op = body["operation"]
            if op == "remove-document":
                if body["document-id"] not in self.library:
                    return httpx.Response(200, json={"error": {"type": "not-found"}})
                del self.library[body["document-id"]]
            elif op == "add-document":
                meta = body["document-metadata"]
                assert meta["kind"] == "text/plain" and meta["title"] == meta["id"]
                self.library[meta["id"]] = base64.b64decode(body["content"]).decode()
            elif op == "add-processing":
                meta = body["processing-metadata"]
                self.collections.add(meta["collection"])
                doc = meta["document-id"]
                self._extract(meta["collection"], doc, self.library[doc])
            return httpx.Response(200, json={})
        if path.endswith("/service/triples"):
            rows = [
                {"s": s, "p": p, "o": o}
                for s, p, o, g in self.store.get(body["collection"], [])
                if (body.get("g") is None or body["g"] == g)
                and all(body.get(k) in (None, v) for k, v in (("s", s), ("p", p), ("o", o)))
            ]
            return httpx.Response(200, json={"response": rows})
        return httpx.Response(404, json={})

    def _extract(self, collection: str, doc_uri: str, text: str) -> None:
        self.loaded.append((collection, doc_uri, text))
        n = len(self.loaded)
        chunk, sg = f"urn:chunk:{n}", f"https://trustgraph.ai/subgraph/{n}"
        rows = self.store.setdefault(collection, [])
        rows.append((i(chunk), i(PROV_DERIVED), i(doc_uri), GRAPH_SOURCE))
        rows.append((i(sg), i(PROV_DERIVED), i(chunk), GRAPH_SOURCE))
        found = [(name, t) for name, t in self.NAMES.items() if name in text]
        found.append(("Zara Ali", "Designer"))  # not in any text
        for name, t in found:
            uri = "https://trustgraph.ai/open-context/" + name.lower().replace(" ", "-")
            for p, o in ((RDF_TYPE, i(class_uri(t))), (RDFS_LABEL, lit(name))):
                rows.append(
                    (
                        i(sg),
                        i(TG_CONTAINS),
                        {"t": "t", "tr": {"s": i(uri), "p": i(p), "o": o}},
                        GRAPH_SOURCE,
                    )
                )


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
            "graph": {
                "ontology": str(onto),
                "extraction": {"enabled": True, "engine": "trustgraph"},
            },
            "sources": [{"id": "company-docs", "kind": "folder", "path": str(docs)}],
        }
    )
    runner = IngestRunner(settings)
    with runner.lock():
        assert all(r.ok for r in runner.ingest(settings.sources))
    return settings


def _run(settings: Settings, fake: FakeTrustGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC_TRUSTGRAPH_TOKEN", "tg_test-token")
    cfg = settings.graph.extraction
    client = TrustGraphClient(cfg.trustgraph, transport=httpx.MockTransport(fake.handler))
    assert settings.graph.ontology is not None
    onto = load_ontology(settings.graph.ontology, settings)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    report = run_trustgraph_extraction(
        settings.database.url, onto, cfg, client, sleep=sleep, clock=lambda: now[0]
    )
    client.close()
    assert report.errors == []
    assert report.documents == 2
    IngestRunner(settings).build_graph()


def test_trustgraph_extraction_follows_the_document_acl(
    setup: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeTrustGraph()
    _run(setup, fake, monkeypatch)

    assert fake.flows == ["oc-ontology"]
    graph = fake.ontologies["open-context"]["@graph"]
    assert {n["@id"] for n in graph if n["@type"] == "owl:Class"} == {
        class_uri("Designer"),
        class_uri("Project"),
    }
    # Two ACLs, two collections; each document went to its own ACL's collection.
    by_text = {text: coll for coll, _uri, text in fake.loaded}
    open_coll = next(c for t, c in by_text.items() if "Ayesha" in t)
    secret_coll = next(c for t, c in by_text.items() if "Omar" in t)
    assert open_coll != secret_coll
    assert fake.collections == {open_coll, secret_coll}
    # Document ids sent are hashes, not paths; the token went as a bearer header.
    assert all(uri.startswith("urn:oc:doc:") and "/" not in uri for _c, uri, _t in fake.loaded)
    assert set(fake.headers) == {"Bearer tg_test-token"}

    svc = ContextService.from_settings(setup)
    try:
        alice = {e.label for e in svc.find_entities("alice", "a").entities}
        carol = {e.label for e in svc.find_entities("carol", "a").entities}
        assert "Ayesha Khan" in alice and "Omar Farooq" not in alice
        assert {"Ayesha Khan", "Omar Farooq"} <= carol
        assert "Zara Ali" not in carol  # made up by the model: not in the text
        assert svc.find_entities("dave", "Khan").entities == []
        ayesha = next(e for e in svc.find_entities("alice", "Ayesha").entities)
        assert len(svc.get_entity("alice", ayesha.id).sources) == 1
    finally:
        svc.close()


def test_unchanged_documents_are_not_sent_again(
    setup: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeTrustGraph()
    _run(setup, fake, monkeypatch)
    assert settings_due(setup) == 0
    sent = len(fake.loaded)
    client = TrustGraphClient(
        setup.graph.extraction.trustgraph, transport=httpx.MockTransport(fake.handler)
    )
    assert setup.graph.ontology is not None
    onto = load_ontology(setup.graph.ontology, setup)
    report = run_trustgraph_extraction(setup.database.url, onto, setup.graph.extraction, client)
    client.close()
    assert report.documents == 0 and len(fake.loaded) == sent


def test_a_silent_trustgraph_stops_the_run_and_stores_nothing(
    setup: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeTrustGraph()
    fake._extract = lambda *a: None  # type: ignore[method-assign]  # accepts, never extracts
    client = TrustGraphClient(
        setup.graph.extraction.trustgraph, transport=httpx.MockTransport(fake.handler)
    )
    assert setup.graph.ontology is not None
    onto = load_ontology(setup.graph.ontology, setup)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    report = run_trustgraph_extraction(
        setup.database.url, onto, setup.graph.extraction, client, sleep=sleep, clock=lambda: now[0]
    )
    client.close()
    assert report.documents == 0 and report.pending == 2
    assert len(report.errors) == 1 and "wait ran out" in report.errors[0]


def settings_due(settings: Settings) -> int:
    import psycopg

    with psycopg.connect(settings.database.url) as conn:
        row = conn.execute(
            "SELECT count(*) FROM documents d LEFT JOIN graph_extractions x "
            "ON x.document_id = d.id WHERE x.document_id IS NULL"
        ).fetchone()
    return int(row[0]) if row else 0
