"""Build the knowledge graph from the index, following the ontology.

Input is only what ingestion already stored: row documents (their rendered
column values in ``documents.metadata``) and chunk text. So the graph can never
contain a column the source config does not list, and it is rebuilt from scratch
on every run, in one transaction (readers see the old graph or the new one).

Provenance doubles as access control: every entity and relation records the
documents it came from, and the reader shows it only to callers who may read all
of them. Merging an entity from several rows therefore makes it *harder* to see,
never easier.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from open_context.core.connectors.postgres import ROW_MEDIA_TYPE, SCHEMA_MEDIA_TYPE
from open_context.core.models import GraphBuildReport, PropertyValue
from open_context.core.ontology import (
    Ontology,
    TableMapping,
    TargetMapping,
    convert_value,
    entity_id,
    render_template,
)

log = logging.getLogger(__name__)

_ROWS_SQL = """
SELECT id, metadata FROM documents
WHERE source_id = %s AND media_type = %s AND metadata->>'table' = %s
ORDER BY id
"""
_CHUNKS_SQL = """
SELECT c.id, c.document_id, c.text FROM chunks c JOIN documents d ON d.id = c.document_id
WHERE d.media_type <> %s
ORDER BY c.id
"""


@dataclass
class _Entity:
    id: str
    type: str
    label: str
    aliases: set[str] = field(default_factory=set)
    properties: dict[str, PropertyValue] = field(default_factory=dict)
    sources: set[str] = field(default_factory=set)
    primary: bool = False
    """Built by an entity mapping (not only as a relation target)."""


@dataclass
class _PendingRelation:
    subject_id: str
    predicate: str
    target: TargetMapping
    values: dict[str, str]
    document_id: str
    where: str


class GraphBuilder:
    """Rebuilds ``graph_*`` tables from the store."""

    def __init__(
        self,
        url: str,
        ontology: Ontology,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not url:
            raise ValueError("database url is empty (set OC_DATABASE_URL)")
        self._url = url
        self._onto = ontology
        self._clock = clock

    def build(self) -> GraphBuildReport:
        """Rebuild the whole graph; returns counts and the rows/links that were skipped."""
        report = GraphBuildReport()
        with psycopg.connect(self._url, row_factory=dict_row) as conn, conn.transaction():
            entities: dict[str, _Entity] = {}
            pending: list[_PendingRelation] = []
            for mapping in self._onto.mappings:
                rows = conn.execute(
                    _ROWS_SQL, (mapping.source, ROW_MEDIA_TYPE, mapping.table)
                ).fetchall()
                self._entities_from_rows(mapping, rows, entities, pending, report)
            relations = self._relations(pending, entities, report)
            chunks = conn.execute(_CHUNKS_SQL, (SCHEMA_MEDIA_TYPE,)).fetchall()
            mentions = self._mentions(entities, chunks)
            self._write(conn, entities, relations, mentions)
        report.entities = len(entities)
        report.relations = len(relations)
        report.mentions = len(mentions)
        for issue in report.issues:
            log.warning("graph: %s", issue)
        return report

    # -- entities ---------------------------------------------------------------------

    def _entities_from_rows(
        self,
        mapping: TableMapping,
        rows: list[dict[str, Any]],
        entities: dict[str, _Entity],
        pending: list[_PendingRelation],
        report: GraphBuildReport,
    ) -> None:
        em = mapping.entity
        tdef = self._onto.types[em.type]
        for row in rows:
            meta = row["metadata"] or {}
            where = f"{mapping.table} {meta.get('row_key', row['id'])}"
            values = meta.get("values")
            if not isinstance(values, dict):
                report.issues.append(
                    f"{mapping.table}: rows have no stored values; run `oc ingest` again"
                )
                return
            values = {str(k): str(v) for k, v in values.items()}
            key = render_template(em.key, values)
            label = render_template(em.label, values)
            if key is None or label is None:
                report.issues.append(f"{where}: key or label is empty")
                continue
            props: dict[str, PropertyValue] = {}
            bad = False
            for prop, column in em.properties.items():
                pdef = tdef.properties[prop]
                raw = values.get(column)
                if raw is None:
                    if pdef.required:
                        report.issues.append(f"{where}: required {prop} is missing")
                        bad = True
                    continue
                try:
                    props[prop] = convert_value(raw, pdef)
                except ValueError as e:
                    report.issues.append(f"{where}: {prop}: {e}")
                    bad = True
            if bad:
                continue
            eid = entity_id(em.type, key)
            existing = entities.get(eid)
            if existing is not None and existing.primary:
                report.issues.append(f"{where}: duplicate entity {eid}")
                continue
            ent = existing or _Entity(id=eid, type=em.type, label=label)
            ent.label, ent.properties, ent.primary = label, props, True
            ent.aliases |= {a for t in em.aliases if (a := render_template(t, values))}
            ent.sources.add(row["id"])
            entities[eid] = ent
            for rm in mapping.relations:
                pending.append(
                    _PendingRelation(eid, rm.predicate, rm.target, values, row["id"], where)
                )

    # -- relations --------------------------------------------------------------------

    def _relations(
        self,
        pending: list[_PendingRelation],
        entities: dict[str, _Entity],
        report: GraphBuildReport,
    ) -> dict[tuple[str, str, str], set[str]]:
        out: dict[tuple[str, str, str], set[str]] = {}
        # Targets that create entities first, so label matching can find them too.
        for p in sorted(pending, key=lambda p: p.target.match_label is not None):
            obj = self._target(p, entities, report)
            if obj is not None:
                out.setdefault((p.subject_id, p.predicate, obj), set()).add(p.document_id)
        for predicate, rdef in self._onto.relations.items():
            if rdef.cardinality != "one":
                continue
            per_subject: dict[str, list[tuple[str, str, str]]] = {}
            for triple in out:
                if triple[1] == predicate:
                    per_subject.setdefault(triple[0], []).append(triple)
            for subject, triples in per_subject.items():
                if len(triples) > 1:
                    report.issues.append(
                        f"{subject}: {predicate} allows one object, found {len(triples)}; none kept"
                    )
                    for t in triples:
                        del out[t]
        return out

    def _target(
        self, p: _PendingRelation, entities: dict[str, _Entity], report: GraphBuildReport
    ) -> str | None:
        t = p.target
        if t.match_label is not None:
            wanted = render_template(t.match_label, p.values)
            if wanted is None:
                report.issues.append(f"{p.where}: {p.predicate}: empty value")
                return None
            found = [
                e.id
                for e in entities.values()
                if e.type == t.type and e.label.casefold() == wanted.casefold()
            ]
            if len(found) != 1:
                what = "no" if not found else "more than one"
                report.issues.append(f"{p.where}: {p.predicate}: {what} {t.type} {wanted!r}")
                return None
            return found[0]
        key = render_template(t.key or "", p.values)
        label = render_template(t.label or "", p.values)
        if key is None or label is None:
            return None  # optional link: the row names no target
        tid = entity_id(t.type, key)
        ent = entities.setdefault(tid, _Entity(id=tid, type=t.type, label=label))
        if ent.type != t.type:
            report.issues.append(f"{p.where}: {tid} already exists as {ent.type}")
            return None
        ent.sources.add(p.document_id)
        return tid

    # -- mentions ---------------------------------------------------------------------

    def _mentions(
        self, entities: dict[str, _Entity], chunks: list[dict[str, Any]]
    ) -> dict[tuple[str, str], tuple[int, int]]:
        cfg = self._onto.mentions
        patterns: list[tuple[_Entity, re.Pattern[str]]] = []
        for ent in entities.values():
            if ent.type not in cfg.types:
                continue
            terms = sorted(
                {t for t in (ent.label, *ent.aliases) if len(t) >= cfg.min_label_chars},
                key=len,
                reverse=True,
            )
            if terms:
                alt = "|".join(re.escape(t) for t in terms)
                patterns.append(
                    (ent, re.compile(rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])", re.IGNORECASE))
                )
        out: dict[tuple[str, str], tuple[int, int]] = {}
        for ch in chunks:
            for ent, pat in patterns:
                if ch["document_id"] in ent.sources:
                    continue  # an entity's own rows are its sources, not mentions
                if m := pat.search(ch["text"]):
                    out[(ent.id, ch["id"])] = (m.start(), m.end())
        return out

    # -- write ------------------------------------------------------------------------

    def _write(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        entities: dict[str, _Entity],
        relations: dict[tuple[str, str, str], set[str]],
        mentions: dict[tuple[str, str], tuple[int, int]],
    ) -> None:
        now = self._clock()
        conn.execute("DELETE FROM graph_mentions")
        conn.execute("DELETE FROM graph_relations")
        conn.execute("DELETE FROM graph_entities")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO graph_entities (id, type, label, aliases, properties, "
                "source_document_ids, built_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        e.id,
                        e.type,
                        e.label,
                        sorted(e.aliases - {e.label}),
                        json.dumps(e.properties),
                        sorted(e.sources),
                        now,
                    )
                    for e in entities.values()
                ],
            )
            cur.executemany(
                "INSERT INTO graph_relations (subject_id, predicate, object_id, "
                "source_document_ids) VALUES (%s, %s, %s, %s)",
                [(s, p, o, sorted(docs)) for (s, p, o), docs in relations.items()],
            )
            cur.executemany(
                "INSERT INTO graph_mentions (entity_id, chunk_id, match_start, match_end) "
                "VALUES (%s, %s, %s, %s)",
                [(e, c, start, end) for (e, c), (start, end) in mentions.items()],
            )
