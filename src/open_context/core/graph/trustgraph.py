"""TrustGraph as the extraction engine (D63, a prototype).

Instead of our own prompt (``extract.py``), a local TrustGraph reads documents
with its ontology flow and our ontology. What it finds comes back into
``graph_extractions`` in the same shape and goes through the same checks
(``parse_entities``): the type, properties and relations must be declared, and
every name and value must appear in the text. From there the graph build is
unchanged, so an extracted entity still has the document as its only source and
follows that document's ACL.

TrustGraph keeps its own copy of what it was sent. To keep documents with
different readers apart there too, each distinct ACL gets its own collection
(``oc-acl-<hash>``). Nobody is meant to query TrustGraph directly: its ports are
bound to 127.0.0.1 and its token stays in an environment variable.

Per document:

1. ``text-load`` into the ACL's collection, under ``urn:oc:doc:<hash>``.
2. Wait until TrustGraph's provenance shows extraction for it (chunks derived
   from the document, subgraphs derived from the chunks) and stops growing.
3. Read the triples each subgraph contains (``tg:contains``), turn them into
   entities, and check them with ``parse_entities``.

Logs and errors carry counts and document ids, never text or names.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
import uuid
from base64 import b64encode
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
import psycopg
from psycopg.rows import dict_row

from open_context.core.config import ExtractionConfig, TrustGraphConfig
from open_context.core.connectors.postgres import ROW_MEDIA_TYPE, SCHEMA_MEDIA_TYPE
from open_context.core.graph.extract import (
    _DUE_SQL,
    ExtractionReport,
    _document_text,
    _table_exists,
    extractable_types,
    extraction_relations,
    parse_entities,
    vocab_key,
)
from open_context.core.ontology import Ontology

log = logging.getLogger(__name__)

OC = "https://open-context.local/ontology#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
PROV_DERIVED = "http://www.w3.org/ns/prov#wasDerivedFrom"
TG_CONTAINS = "https://trustgraph.ai/ns/contains"
GRAPH_SOURCE = "urn:graph:source"
_XSD = {
    "string": "xsd:string",
    "integer": "xsd:integer",
    "number": "xsd:decimal",
    "date": "xsd:date",
    "boolean": "xsd:boolean",
}


class TrustGraphError(RuntimeError):
    """TrustGraph could not be reached or refused a request."""


# -- the ontology, in TrustGraph's config format -----------------------------------------


def class_uri(type_name: str) -> str:
    return f"{OC}{type_name}"


def relation_uri(name: str) -> str:
    return f"{OC}{name}"


def property_uri(type_name: str, prop: str) -> str:
    """``Type_prop``: one id per type, so two types may share a property name."""
    return f"{OC}{type_name}_{prop}"


def tg_ontology(onto: Ontology, types: list[str]) -> str:
    """The extractable part of our ontology as OWL in JSON-LD (TrustGraph's format).

    TrustGraph names each element by the last part of its URI, so classes keep
    our type names, relations their names, and properties become ``Type_prop``.
    """

    def text(value: str) -> dict[str, str]:
        return {"@value": value, "@language": "en"}

    def ref(uri: str) -> dict[str, str]:
        return {"@id": uri}

    graph: list[dict[str, Any]] = []
    for t in types:
        node: dict[str, Any] = {"@id": class_uri(t), "@type": "owl:Class", "rdfs:label": text(t)}
        if onto.types[t].description:
            node["rdfs:comment"] = text(onto.types[t].description)
        graph.append(node)
        for p, pdef in onto.types[t].properties.items():
            comment = pdef.description
            if pdef.enum:
                comment = (comment + " " if comment else "") + "One of: " + ", ".join(pdef.enum)
            prop: dict[str, Any] = {
                "@id": property_uri(t, p),
                "@type": "owl:DatatypeProperty",
                "rdfs:label": text(p.replace("_", " ")),
                "rdfs:domain": ref(class_uri(t)),
                "rdfs:range": ref(_XSD.get(pdef.datatype, "xsd:string")),
            }
            if comment:
                prop["rdfs:comment"] = text(comment)
            graph.append(prop)
    for name, r in extraction_relations(onto, types).items():
        rel: dict[str, Any] = {
            "@id": relation_uri(name),
            "@type": ["owl:ObjectProperty"]
            + (["owl:FunctionalProperty"] if r.cardinality == "one" else []),
            "rdfs:label": text(name.replace("_", " ")),
            "rdfs:domain": ref(class_uri(r.domain)),
            "rdfs:range": ref(class_uri(r.range)),
        }
        if r.description:
            rel["rdfs:comment"] = text(r.description)
        graph.append(rel)
    doc = {
        "@context": {
            "owl": "http://www.w3.org/2002/07/owl#",
            "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
            "xsd": "http://www.w3.org/2001/XMLSchema#",
            "base": OC,
        },
        "@graph": [
            {"@id": OC.rstrip("#"), "@type": "owl:Ontology", "rdfs:label": text("Open Context")},
            *graph,
        ],
    }
    return json.dumps(doc, ensure_ascii=False)


def collection_for(acl: list[str]) -> str:
    """One collection per distinct set of readers."""
    digest = hashlib.sha256("\n".join(sorted(set(acl))).encode()).hexdigest()[:16]
    return f"oc-acl-{digest}"


def document_uri(doc_id: str) -> str:
    """The id TrustGraph gets: a hash, so paths do not leave the machine as ids."""
    return "urn:oc:doc:" + hashlib.sha256(doc_id.encode()).hexdigest()[:32]


# -- the client ------------------------------------------------------------------------


def _is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "::1") or host.startswith("127.")


class TrustGraphClient:
    """Minimal REST client for the TrustGraph API gateway."""

    def __init__(
        self,
        cfg: TrustGraphConfig,
        *,
        allow_remote: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not _is_loopback(cfg.url) and not allow_remote:
            raise TrustGraphError(
                "trustgraph.url is not a loopback address; documents would leave "
                "the machine (set llm.allow_remote_documents to allow it)"
            )
        self.cfg = cfg
        token = os.environ.get(cfg.token_env, "")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._http = httpx.Client(
            base_url=cfg.url.rstrip("/") + "/api/v1/",
            headers=headers,
            timeout=60.0,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def request(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {"workspace": "default", **payload}
        try:
            resp = self._http.post(path, json=body)
        except httpx.HTTPError as e:
            raise TrustGraphError(f"{path}: {type(e).__name__}") from None
        if resp.status_code != 200:
            raise TrustGraphError(f"{path}: HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            raise TrustGraphError(f"{path}: the reply is not JSON") from None
        err = data.get("error") if isinstance(data, dict) else None
        if err:
            what = err.get("type", "error") if isinstance(err, dict) else "error"
            raise TrustGraphError(f"{path}: {what}")
        return data if isinstance(data, dict) else {}

    # setup

    def put_ontology(self, ontology_id: str, definition: str) -> None:
        self.request(
            "config",
            {
                "operation": "put",
                "values": [{"type": "ontology", "key": ontology_id, "value": definition}],
            },
        )

    def ensure_flow(self, flow_id: str) -> None:
        flows = self.request("flow", {"operation": "list-flows"}).get("flow-ids") or []
        if flow_id not in flows:
            self.request(
                "flow",
                {
                    "operation": "start-flow",
                    "flow-id": flow_id,
                    "blueprint-name": "ontology",
                    "description": "Open Context entity extraction",
                },
            )

    def ensure_collection(self, collection: str) -> None:
        self.request(
            "collection-management",
            {
                "operation": "update-collection",
                "collection": collection,
                "name": collection,
                "description": "Open Context documents that share one ACL",
                "tags": ["open-context"],
            },
        )

    # documents and triples

    def load_text(self, flow_id: str, collection: str, doc_uri: str, text: str) -> None:
        """Add the text to TrustGraph's library and process it with the flow.

        The title is the hashed id too: no file names leave Open Context. A copy
        left by an earlier, interrupted run is removed first.
        """
        with contextlib.suppress(TrustGraphError):  # not there: the normal case
            self.request("librarian", {"operation": "remove-document", "document-id": doc_uri})
        self.request(
            "librarian",
            {
                "operation": "add-document",
                "document-metadata": {
                    "id": doc_uri,
                    "time": int(time.time()),
                    "kind": "text/plain",
                    "title": doc_uri,
                    "comments": "",
                    "metadata": [],
                    "tags": ["open-context"],
                },
                "content": b64encode(text.encode("utf-8")).decode("ascii"),
            },
        )
        self.request(
            "librarian",
            {
                "operation": "add-processing",
                "processing-metadata": {
                    "id": f"{doc_uri}:extract:{uuid.uuid4().hex[:12]}",
                    "document-id": doc_uri,
                    "time": int(time.time()),
                    "flow": flow_id,
                    "collection": collection,
                    "tags": ["open-context"],
                },
            },
        )

    def triples(
        self,
        flow_id: str,
        collection: str,
        *,
        s: dict[str, Any] | None = None,
        p: str | None = None,
        o: dict[str, Any] | None = None,
        g: str | None = None,
        limit: int = 10000,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"collection": collection, "limit": limit}
        if s is not None:
            payload["s"] = s
        if p is not None:
            payload["p"] = iri(p)
        if o is not None:
            payload["o"] = o
        if g is not None:
            payload["g"] = g
        resp = self.request(f"flow/{flow_id}/service/triples", payload).get("response")
        return [t for t in resp or [] if isinstance(t, dict)]


def iri(value: str) -> dict[str, Any]:
    return {"t": "i", "i": value}


def _term_value(term: dict[str, Any]) -> str | None:
    if term.get("t") == "i":
        return str(term.get("i", ""))
    if term.get("t") == "l":
        return str(term.get("v", ""))
    return None


# -- triples back into entities ---------------------------------------------------------


def document_triples(
    client: TrustGraphClient, flow_id: str, collection: str, doc_uri: str
) -> tuple[int, list[tuple[str, str, dict[str, Any]]]]:
    """(subgraphs found, extracted triples) for one document, via provenance.

    document <- chunk <- subgraph -contains-> <<s p o>>
    """
    chunks = [
        _term_value(t["s"])
        for t in client.triples(flow_id, collection, p=PROV_DERIVED, o=iri(doc_uri), g=GRAPH_SOURCE)
    ]
    subgraphs: list[str] = []
    for chunk in filter(None, chunks):
        for t in client.triples(flow_id, collection, p=PROV_DERIVED, o=iri(chunk), g=GRAPH_SOURCE):
            sg = _term_value(t["s"])
            if sg and "/subgraph/" in sg:
                subgraphs.append(sg)
    out: list[tuple[str, str, dict[str, Any]]] = []
    for sg in subgraphs:
        for t in client.triples(flow_id, collection, s=iri(sg), p=TG_CONTAINS, g=GRAPH_SOURCE):
            quoted = t.get("o", {})
            inner = quoted.get("tr") if quoted.get("t") == "t" else None
            if not isinstance(inner, dict):
                continue
            s_val = _term_value(inner.get("s", {}))
            p_val = _term_value(inner.get("p", {}))
            if s_val and p_val:
                out.append((s_val, p_val, inner.get("o", {})))
    return len(subgraphs), out


def triples_to_reply(
    triples: list[tuple[str, str, dict[str, Any]]], onto: Ontology, types: list[str]
) -> str:
    """Turn TrustGraph's triples into the JSON reply ``parse_entities`` checks."""
    type_of_class = {class_uri(t): t for t in types}
    relation_of = {relation_uri(r): r for r in extraction_relations(onto, types)}
    prop_of = {property_uri(t, p): (t, p) for t in types for p in onto.types[t].properties}

    etype: dict[str, str] = {}
    name: dict[str, str] = {}
    for s, p, o in triples:
        value = _term_value(o)
        if p == RDF_TYPE and value in type_of_class:
            etype[s] = type_of_class[value]
        elif p == RDFS_LABEL and value and s not in name:
            name[s] = value
    entities: dict[str, dict[str, Any]] = {}
    for s, t in etype.items():
        if s in name:
            entities[s] = {"type": t, "name": name[s], "properties": {}, "relations": []}
    for s, p, o in triples:
        ent = entities.get(s)
        if ent is None:
            continue
        value = _term_value(o)
        if p in relation_of and o.get("t") == "i" and value in entities:
            link = {"predicate": relation_of[p], "object": entities[value]["name"]}
            if link not in ent["relations"]:
                ent["relations"].append(link)
        elif p in prop_of and o.get("t") == "l" and value is not None:
            owner, prop = prop_of[p]
            if owner == ent["type"]:
                ent["properties"].setdefault(prop, value)
    return json.dumps({"entities": list(entities.values())}, ensure_ascii=False)


# -- one run ---------------------------------------------------------------------------


def _wait_for(
    client: TrustGraphClient,
    flow_id: str,
    collection: str,
    doc_uri: str,
    wait_seconds: int,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    settle: float = 20.0,
    poll: float = 5.0,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Poll provenance until the document's triples stop growing (or time runs out)."""
    deadline = clock() + wait_seconds
    last_count = -1
    stable_since: float | None = None
    triples: list[tuple[str, str, dict[str, Any]]] = []
    while clock() < deadline:
        subgraphs, triples = document_triples(client, flow_id, collection, doc_uri)
        count = subgraphs * 100000 + len(triples)
        if subgraphs and count == last_count:
            stable_since = stable_since or clock()
            if clock() - stable_since >= settle:
                return triples
        else:
            stable_since = None
        last_count = count
        sleep(poll)
    if not triples:
        raise TrustGraphError("no extraction result before the wait ran out")
    return triples


def run_trustgraph_extraction(
    url: str,
    onto: Ontology,
    cfg: ExtractionConfig,
    client: TrustGraphClient,
    *,
    limit: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> ExtractionReport:
    """Send up to ``limit`` due documents to TrustGraph and store what came back."""
    tg = cfg.trustgraph
    report = ExtractionReport(types=extractable_types(onto, cfg))
    if not report.types:
        return report
    vocab = "tg:" + vocab_key(onto, report.types)
    limit = limit or cfg.max_documents_per_run
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        if not _table_exists(conn):
            report.errors.append("graph_extractions does not exist yet; run `oc init-db`")
            return report
        params = {"row": ROW_MEDIA_TYPE, "schema": SCHEMA_MEDIA_TYPE, "vocab": vocab}
        due = conn.execute(_DUE_SQL, params).fetchall()
        if due[:limit]:
            try:
                client.put_ontology(tg.ontology_id, tg_ontology(onto, report.types))
                client.ensure_flow(tg.flow)
            except TrustGraphError as e:
                report.errors.append(f"TrustGraph setup failed ({e})")
                return report
        for doc in due[:limit]:
            doc_id = str(doc["id"])
            acl_row = conn.execute("SELECT acl FROM documents WHERE id = %s", (doc_id,)).fetchone()
            acl = list(acl_row["acl"]) if acl_row else []
            text = _document_text(conn, doc_id, cfg.max_chars)
            entities: list[dict[str, Any]] = []
            if text and acl:
                collection = collection_for(acl)
                doc_uri = document_uri(doc_id + "@" + str(doc["content_hash"]))
                try:
                    client.ensure_collection(collection)
                    client.load_text(tg.flow, collection, doc_uri, text)
                    triples = _wait_for(
                        client, tg.flow, collection, doc_uri, tg.wait_seconds, sleep, clock
                    )
                except TrustGraphError as e:
                    # TrustGraph is down or slow: stop and retry these documents later.
                    report.errors.append(f"{doc_id}: TrustGraph failed ({e})")
                    break
                reply = triples_to_reply(triples, onto, report.types)
                entities, _notes = parse_entities(reply, onto, report.types, text, cfg.max_entities)
            conn.execute(
                "INSERT INTO graph_extractions (document_id, content_hash, vocab, model, entities) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (document_id) DO UPDATE SET "
                "content_hash = EXCLUDED.content_hash, vocab = EXCLUDED.vocab, "
                "model = EXCLUDED.model, entities = EXCLUDED.entities, extracted_at = now()",
                (doc_id, doc["content_hash"], vocab, "trustgraph", json.dumps(entities)),
            )
            report.documents += 1
            report.entities += len(entities)
        conn.execute(
            "DELETE FROM graph_extractions x WHERE NOT EXISTS "
            "(SELECT 1 FROM documents d WHERE d.id = x.document_id)"
        )
        report.pending = len(conn.execute(_DUE_SQL, params).fetchall())
    log.info(
        "trustgraph extraction: %d document(s) read, %d entities, %d still due",
        report.documents,
        report.entities,
        report.pending,
    )
    return report
