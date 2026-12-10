"""Find entities in documents with the local LLM (D61, a prototype).

Tables are the main source of graph entities (``builder.py``). This module adds
entities that only documents describe, such as designers listed in a folder of
CVs, and relations from them to entities that tables built (a project's pilot
customer). For a type that a table builds, a document can only refer to an
existing entity of it, never create a new one.

Per document, the first chunks (up to ``max_chars``) and the extractable part of
the ontology go to the **local** Ollama model, which returns entities with
properties and relations. Every item is checked before it is stored:

* the type must be extractable, the properties declared for it (and convert to
  their datatype and enum), and each relation declared between the two types;
* the entity's name, and each property value (except booleans), must appear in
  the text that was sent (case-insensitive), which drops what the model made up;
* the object of a relation must be another extracted entity of the relation's
  range type; one that is named in the text but not listed is added.

The result is stored per document in ``graph_extractions`` with the document's
content hash. The graph build turns it into entities whose only source is that
document, so they follow its ACL like everything else in the graph: a caller
sees an extracted entity only if they may read every document it came from.

The model sees document text, so only a loopback Ollama URL is accepted (the
proposal client, ``build_proposal_llm``). Logs carry counts, never names.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.rows import dict_row

from open_context.core.config import ExtractionConfig
from open_context.core.connectors.postgres import ROW_MEDIA_TYPE, SCHEMA_MEDIA_TYPE
from open_context.core.interfaces import LLMProvider
from open_context.core.llm import LLMError
from open_context.core.ontology import Ontology, RelationDef, convert_value
from open_context.core.ontology_propose import parse_reply

log = logging.getLogger(__name__)

MAX_NAME_CHARS = 120
MAX_NAME_WORDS = 8
"""Longer "names" are usually a sentence the model copied, not a name."""

_SYSTEM = """\
You find entities in one document for a knowledge graph.
Return JSON only, no markdown and no explanation.

Use ONLY the entity types, properties and relations given in "vocabulary".
List every entity of these types that the document names, even when it says
little about it. Its "name" must be copied exactly as it is written in the
document. Do not guess property values:
leave a property out unless the document states it.

Reply with this shape:
{
  "entities": [
    {
      "type": "TypeName",
      "name": "name as written in the document",
      "properties": {"property_name": "value"},
      "relations": [{"predicate": "relation_name", "object": "name of another entity in this list"}]
    }
  ]
}
If the document describes none, return {"entities": []}.
"""

_DUE_SQL = """
SELECT d.id, d.title, d.content_hash
FROM documents d
LEFT JOIN graph_extractions x ON x.document_id = d.id
WHERE d.media_type NOT IN (%(row)s, %(schema)s)
  AND (x.document_id IS NULL OR x.content_hash <> d.content_hash OR x.vocab <> %(vocab)s)
ORDER BY d.ingested_at DESC, d.id
"""


def extractable_types(onto: Ontology, cfg: ExtractionConfig) -> list[str]:
    """Types to look for: ``cfg.types``, or every ontology type.

    For a type whose entities come from table rows (``table_types``) a document
    can only refer to an existing entity; the graph build never creates one.
    """
    if cfg.types is not None:
        return [t for t in cfg.types if t in onto.types]
    return sorted(onto.types)


def table_types(onto: Ontology) -> frozenset[str]:
    """Types that an entity mapping builds from rows (the table is the authority)."""
    return frozenset(m.entity.type for m in onto.mappings)


def extraction_relations(onto: Ontology, types: list[str]) -> dict[str, RelationDef]:
    """Relations whose domain and range are both extractable."""
    wanted = set(types)
    return {
        name: rdef
        for name, rdef in onto.relations.items()
        if rdef.domain in wanted and rdef.range in wanted
    }


def vocabulary(onto: Ontology, types: list[str]) -> dict[str, Any]:
    """The part of the ontology the model is shown (and that ``vocab`` hashes)."""
    return {
        "types": {
            t: {
                "description": onto.types[t].description,
                "properties": {
                    p: {
                        "datatype": pdef.datatype,
                        **({"enum": pdef.enum} if pdef.enum else {}),
                        "description": pdef.description,
                    }
                    for p, pdef in onto.types[t].properties.items()
                },
            }
            for t in types
        },
        "relations": {
            name: {"domain": r.domain, "range": r.range, "description": r.description}
            for name, r in extraction_relations(onto, types).items()
        },
    }


def vocab_key(onto: Ontology, types: list[str]) -> str:
    """Short hash of the vocabulary; a change makes every document due again."""
    data = json.dumps(vocabulary(onto, types), sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def build_prompt(onto: Ontology, types: list[str], title: str, text: str) -> str:
    """JSON prompt: the vocabulary and one document."""
    payload = {"vocabulary": vocabulary(onto, types), "document": {"title": title, "text": text}}
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _normal(text: str) -> str:
    return " ".join(text.split()).casefold()


def parse_entities(
    reply: str, onto: Ontology, types: list[str], text: str, max_entities: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """Checked entities from a model reply, plus notes on what was dropped.

    Each entity is ``{"type", "name", "properties", "relations": [{"predicate",
    "object_type", "object"}]}``. Raises ValueError if the reply is not JSON.
    """
    payload = parse_reply(reply)
    if payload is None:
        raise ValueError("the reply was not JSON")
    raw = payload.get("entities")
    if not isinstance(raw, list):
        raise ValueError("the reply has no 'entities' list")
    allowed = set(types)
    haystack = _normal(text)
    notes: list[str] = []
    entities: dict[tuple[str, str], dict[str, Any]] = {}
    wanted_relations: list[tuple[tuple[str, str], Any]] = []
    for item in raw:
        if len(entities) >= max_entities:
            notes.append(f"more than {max_entities} entities; the rest dropped")
            break
        if not isinstance(item, dict):
            continue
        etype, name = item.get("type"), item.get("name")
        if not isinstance(etype, str) or etype not in allowed:
            notes.append("entity of a type that is not extractable dropped")
            continue
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_CHARS:
            notes.append(f"{etype} without a usable name dropped")
            continue
        name = " ".join(name.split())
        if len(name.split()) > MAX_NAME_WORDS:
            notes.append(f"{etype} whose name is a sentence dropped")
            continue
        if _normal(name) not in haystack:
            notes.append(f"{etype} whose name is not in the text dropped")
            continue
        key = (etype, name.casefold())
        if key in entities:
            continue
        props: dict[str, Any] = {}
        raw_props = item.get("properties")
        for pname, value in raw_props.items() if isinstance(raw_props, dict) else []:
            pdef = onto.types[etype].properties.get(str(pname))
            if pdef is None or value is None or isinstance(value, dict | list):
                notes.append(f"{etype}: undeclared or unusable property dropped")
                continue
            if isinstance(value, bool):
                value = "true" if value else "false"
            try:
                converted = convert_value(str(value), pdef)
            except ValueError:
                notes.append(f"{etype}.{pname}: value does not fit its datatype; dropped")
                continue
            if pdef.enum and converted not in pdef.enum:
                notes.append(f"{etype}.{pname}: value not in the enum; dropped")
                continue
            if not isinstance(converted, bool) and _normal(str(value)) not in haystack:
                notes.append(f"{etype}.{pname}: value is not in the text; dropped")
                continue
            props[str(pname)] = converted
        entities[key] = {"type": etype, "name": name, "properties": props, "relations": []}
        wanted_relations.append((key, item.get("relations")))

    by_name: dict[str, list[dict[str, Any]]] = {}
    for ent in entities.values():
        by_name.setdefault(ent["name"].casefold(), []).append(ent)
    declared = extraction_relations(onto, types)
    for key, raw_rels in wanted_relations:
        subject = entities[key]
        for rel in raw_rels if isinstance(raw_rels, list) else []:
            if not isinstance(rel, dict):
                continue
            predicate, obj = rel.get("predicate"), rel.get("object")
            rdef = declared.get(predicate) if isinstance(predicate, str) else None
            if rdef is None or rdef.domain != subject["type"] or not isinstance(obj, str):
                notes.append(f"{subject['type']}: undeclared relation dropped")
                continue
            obj = " ".join(obj.split())
            targets = [e for e in by_name.get(obj.casefold(), []) if e["type"] == rdef.range]
            if (
                not targets
                and obj
                and len(obj) <= MAX_NAME_CHARS
                and len(obj.split()) <= MAX_NAME_WORDS
                and _normal(obj) in haystack
                and len(entities) < max_entities
            ):
                # Models often name the object of a relation without listing it
                # as an entity. It is in the text, so it is added.
                new = {"type": rdef.range, "name": obj, "properties": {}, "relations": []}
                entities[(rdef.range, obj.casefold())] = new
                by_name.setdefault(obj.casefold(), []).append(new)
                targets = [new]
            if len(targets) != 1:
                notes.append(f"{predicate}: object is not one extracted {rdef.range}; dropped")
                continue
            link = {"predicate": predicate, "object_type": rdef.range, "object": targets[0]["name"]}
            if link not in subject["relations"]:
                subject["relations"].append(link)
    return list(entities.values()), notes


@dataclass
class ExtractionReport:
    """What one extraction run did (counts only)."""

    documents: int = 0
    """Documents read (stored, even when nothing was found)."""
    entities: int = 0
    pending: int = 0
    """Documents still due after this run."""
    types: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    """Per document, without content: ``<document id>: <reason>``."""


def _table_exists(conn: psycopg.Connection[dict[str, Any]]) -> bool:
    row = conn.execute("SELECT to_regclass('graph_extractions') IS NOT NULL AS ok").fetchone()
    return bool(row and row["ok"])


def _document_text(conn: psycopg.Connection[dict[str, Any]], doc_id: str, max_chars: int) -> str:
    parts: list[str] = []
    used = 0
    for row in conn.execute(
        "SELECT text FROM chunks WHERE document_id = %s ORDER BY ordinal", (doc_id,)
    ):
        piece = str(row["text"]).strip()
        if not piece:
            continue
        room = max_chars - used
        if room <= 0:
            break
        parts.append(piece[:room])
        used += len(parts[-1]) + 2
    return "\n\n".join(parts)


def run_extraction(
    url: str,
    onto: Ontology,
    cfg: ExtractionConfig,
    llm: LLMProvider,
    *,
    limit: int | None = None,
) -> ExtractionReport:
    """Read up to ``limit`` due documents (new content first) and store what was found."""
    report = ExtractionReport(types=extractable_types(onto, cfg))
    if not report.types:
        return report
    vocab = vocab_key(onto, report.types)
    limit = limit or cfg.max_documents_per_run
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        if not _table_exists(conn):
            report.errors.append("graph_extractions does not exist yet; run `oc init-db`")
            return report
        params = {"row": ROW_MEDIA_TYPE, "schema": SCHEMA_MEDIA_TYPE, "vocab": vocab}
        due = conn.execute(_DUE_SQL, params).fetchall()
        for doc in due[:limit]:
            text = _document_text(conn, str(doc["id"]), cfg.max_chars)
            entities: list[dict[str, Any]] = []
            if text:
                prompt = build_prompt(onto, report.types, str(doc["title"]), text)
                try:
                    reply = llm.complete(_SYSTEM, prompt)
                except LLMError as e:
                    # Probably the model server: stop and retry these documents later.
                    report.errors.append(f"{doc['id']}: LLM failed ({e})")
                    break
                try:
                    entities, _notes = parse_entities(
                        reply, onto, report.types, text, cfg.max_entities
                    )
                except ValueError as e:
                    # Stored as "nothing found" so one bad reply is not retried forever.
                    report.errors.append(f"{doc['id']}: {e}")
            conn.execute(
                "INSERT INTO graph_extractions (document_id, content_hash, vocab, model, entities) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (document_id) DO UPDATE SET "
                "content_hash = EXCLUDED.content_hash, vocab = EXCLUDED.vocab, "
                "model = EXCLUDED.model, entities = EXCLUDED.entities, extracted_at = now()",
                (doc["id"], doc["content_hash"], vocab, llm.model_id, json.dumps(entities)),
            )
            report.documents += 1
            report.entities += len(entities)
        conn.execute(
            "DELETE FROM graph_extractions x WHERE NOT EXISTS "
            "(SELECT 1 FROM documents d WHERE d.id = x.document_id)"
        )
        report.pending = len(conn.execute(_DUE_SQL, params).fetchall())
    log.info(
        "extraction: %d document(s) read, %d entities, %d still due",
        report.documents,
        report.entities,
        report.pending,
    )
    return report


def load_extractions(
    conn: psycopg.Connection[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Stored results for documents whose content has not changed since."""
    if not _table_exists(conn):
        return []
    rows = conn.execute(
        "SELECT x.document_id, x.entities FROM graph_extractions x "
        "JOIN documents d ON d.id = x.document_id AND d.content_hash = x.content_hash "
        "ORDER BY x.document_id"
    ).fetchall()
    return [(str(r["document_id"]), list(r["entities"] or [])) for r in rows]
