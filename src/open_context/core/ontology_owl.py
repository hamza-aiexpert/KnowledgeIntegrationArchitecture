"""OWL/Turtle interchange for the ontology (optional TrustGraph integration).

Export is dependency-free: it writes classes, datatype/object properties,
domain/range, cardinality, and the mapping hints as ``oc:`` annotations. Import
merges a Turtle file back into a *draft*; it needs ``rdflib`` (``uv sync
--extra trustgraph``).

The YAML file stays authoritative. Mappings, keys, label templates, aliases and
mention types have no OWL equivalent, so they travel as annotations for
matching only, and the database draft still decides which rows become entities.
Nothing here applies an ontology: the result is a candidate, like a normal
draft.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

from open_context.core.ontology import Ontology

ONTOLOGY_IRI = "https://open-context.local/ontology"
OC = f"{ONTOLOGY_IRI}#"
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")

_XSD = {
    "string": "xsd:string",
    "integer": "xsd:integer",
    "number": "xsd:decimal",
    "date": "xsd:date",
    "boolean": "xsd:boolean",
}
_XSD_BACK = {
    "string": "string",
    "normalizedString": "string",
    "token": "string",
    "integer": "integer",
    "int": "integer",
    "long": "integer",
    "short": "integer",
    "nonNegativeInteger": "integer",
    "positiveInteger": "integer",
    "decimal": "number",
    "double": "number",
    "float": "number",
    "date": "date",
    "dateTime": "date",
    "boolean": "boolean",
}


class OwlError(ValueError):
    """The OWL file cannot be read or does not fit the draft."""


@dataclass(frozen=True)
class OwlProperty:
    """One datatype property read from an OWL file."""

    name: str
    datatype: str | None = None
    """``None``: the range is missing or not a known XSD type; keep the draft's."""
    required: bool = False
    values: tuple[str, ...] = ()
    description: str = ""
    column: str | None = None


@dataclass(frozen=True)
class OwlType:
    """One class read from an OWL file."""

    name: str
    description: str = ""
    table: str | None = None
    properties: tuple[OwlProperty, ...] = ()


@dataclass(frozen=True)
class OwlRelation:
    """One object property read from an OWL file."""

    name: str
    domain: str
    range: str
    cardinality: str = "many"
    description: str = ""
    table: str | None = None
    target: str | None = None


@dataclass(frozen=True)
class OwlSchema:
    """The vocabulary read from an OWL file, plus what could not be read."""

    types: tuple[OwlType, ...] = ()
    relations: tuple[OwlRelation, ...] = ()
    notes: tuple[str, ...] = ()


# -- export ---------------------------------------------------------------------------


def to_turtle(ontology: Ontology) -> str:
    """Render the ontology as OWL/Turtle, with mapping hints as annotations."""
    lines = [
        "@prefix oc: <https://open-context.local/ontology#> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        "",
        f"<{ONTOLOGY_IRI}> a owl:Ontology ;",
        f"    rdfs:label {_ttl('Open Context ontology')} ;",
        "    rdfs:comment "
        + _ttl(
            "Exported from the Open Context ontology file. Mappings, keys, labels, "
            "aliases and mention types stay in the YAML; the oc: annotations here "
            "carry them back."
        )
        + " .",
        "",
    ]
    for annotation in (
        "table",
        "key",
        "labelTemplate",
        "alias",
        "column",
        "allowedValues",
        "target",
    ):
        lines.append(f"oc:{annotation} a owl:AnnotationProperty .")
    lines.append("")

    mappings_by_type = _mappings_by_type(ontology)
    for name, tdef in ontology.types.items():
        parts = [f"    rdfs:label {_ttl(name)}"]
        if tdef.description:
            parts.append(f"    rdfs:comment {_ttl(tdef.description)}")
        mapping = mappings_by_type.get(name)
        if mapping is not None:
            parts.append(f"    oc:table {_ttl(mapping.table)}")
            parts.append(f"    oc:key {_ttl(mapping.entity.key)}")
            parts.append(f"    oc:labelTemplate {_ttl(mapping.entity.label)}")
            parts.extend(f"    oc:alias {_ttl(alias)}" for alias in mapping.entity.aliases)
        lines.append(f"oc:{name} a owl:Class ;")
        lines.append(" ;\n".join(parts) + " .")
        lines.append("")

        for pname, pdef in tdef.properties.items():
            column = mapping.entity.properties.get(pname) if mapping is not None else None
            lines.append(f"oc:{pname} a owl:DatatypeProperty ;")
            prop_parts = [
                f"    rdfs:label {_ttl(pname)}",
                f"    rdfs:domain oc:{name}",
                f"    rdfs:range {_XSD.get(pdef.datatype, 'xsd:string')}",
            ]
            if pdef.description:
                prop_parts.append(f"    rdfs:comment {_ttl(pdef.description)}")
            if column is not None:
                prop_parts.append(f"    oc:column {_ttl(column)}")
            prop_parts.extend(f"    oc:allowedValues {_ttl(v)}" for v in pdef.enum or ())
            lines.append(" ;\n".join(prop_parts) + " .")
            lines.append("")

        for pname, pdef in tdef.properties.items():
            if not pdef.required:
                continue
            lines.extend(
                [
                    f"oc:{name} rdfs:subClassOf [",
                    "    a owl:Restriction ;",
                    f"    owl:onProperty oc:{pname} ;",
                    "    owl:minCardinality 1",
                    "] .",
                    "",
                ]
            )

    for rname, rdef in ontology.relations.items():
        kinds = ["owl:ObjectProperty"]
        if rdef.cardinality == "one":
            kinds.append("owl:FunctionalProperty")
        lines.append(f"oc:{rname} a {', '.join(kinds)} ;")
        rel_parts = [
            f"    rdfs:label {_ttl(rname)}",
            f"    rdfs:domain oc:{rdef.domain}",
            f"    rdfs:range oc:{rdef.range}",
        ]
        if rdef.description:
            rel_parts.append(f"    rdfs:comment {_ttl(rdef.description)}")
        source = _relation_source(ontology, rname)
        if source is not None:
            table, target = source
            rel_parts.append(f"    oc:table {_ttl(table)}")
            rel_parts.append(f"    oc:target {_ttl(target)}")
        lines.append(" ;\n".join(rel_parts) + " .")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _mappings_by_type(ontology: Ontology) -> dict[str, Any]:
    """First table mapping for each entity type (types may be created as targets)."""
    found: dict[str, Any] = {}
    for mapping in ontology.mappings:
        found.setdefault(mapping.entity.type, mapping)
    return found


def _relation_source(ontology: Ontology, predicate: str) -> tuple[str, str] | None:
    """The table and target template that build a relation, for round-trip matching."""
    for mapping in ontology.mappings:
        for relation in mapping.relations:
            if relation.predicate != predicate:
                continue
            target = relation.target.key or relation.target.match_label or ""
            return mapping.table, target
    return None


def _ttl(value: str) -> str:
    """A Turtle string literal (no language tag, escaped)."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


# -- import ---------------------------------------------------------------------------


def from_turtle(text: str) -> OwlSchema:
    """Read classes, datatype properties and object properties from Turtle."""
    rdflib = _rdflib()
    graph = rdflib.Graph()
    try:
        graph.parse(data=text, format="turtle")
    except Exception as e:  # rdflib raises parser-specific exceptions
        raise OwlError(f"cannot parse the OWL/Turtle file ({type(e).__name__})") from None

    rdf_ns, rdfs_ns, owl_ns = rdflib.RDF, rdflib.RDFS, rdflib.OWL
    iri = rdflib.URIRef
    oc = rdflib.Namespace(OC)
    notes: list[str] = []

    classes: dict[str, Any] = {}
    for subject in graph.subjects(rdf_ns.type, owl_ns.Class):
        if not isinstance(subject, iri):
            continue
        name = _local(subject)
        if name in classes:
            notes.append(f"OWL: two classes share the name {name}; using the first")
            continue
        classes[name] = subject

    datatype_by_domain: dict[str, list[Any]] = {}
    for subject in graph.subjects(rdf_ns.type, owl_ns.DatatypeProperty):
        if not isinstance(subject, iri):
            continue
        domain = graph.value(subject, rdfs_ns.domain)
        if domain is None:
            notes.append(f"OWL: property {_local(subject)} has no rdfs:domain; ignored")
            continue
        datatype_by_domain.setdefault(_local(domain), []).append(subject)

    types: list[OwlType] = []
    for name, subject in classes.items():
        required = _required_properties(graph, subject, rdf_ns, rdfs_ns, owl_ns)
        properties: list[OwlProperty] = []
        seen: set[str] = set()
        for prop in datatype_by_domain.get(name, ()):
            pname = _local(prop)
            if pname in seen:
                notes.append(f"OWL: property {name}.{pname} appears twice; using the first")
                continue
            seen.add(pname)
            range_term = graph.value(prop, rdfs_ns.range)
            datatype = None
            if range_term is not None:
                datatype = _XSD_BACK.get(_local(range_term))
            properties.append(
                OwlProperty(
                    name=pname,
                    datatype=datatype,
                    required=pname in required,
                    values=tuple(str(v) for v in graph.objects(prop, oc.allowedValues)),
                    description=_text(graph.value(prop, rdfs_ns.comment)),
                    column=_text(graph.value(prop, oc.column)) or None,
                )
            )
        types.append(
            OwlType(
                name=name,
                description=_text(graph.value(subject, rdfs_ns.comment)),
                table=_text(graph.value(subject, oc.table)) or None,
                properties=tuple(properties),
            )
        )

    relations: list[OwlRelation] = []
    seen_relations: set[str] = set()
    for subject in graph.subjects(rdf_ns.type, owl_ns.ObjectProperty):
        if not isinstance(subject, iri):
            continue
        name = _local(subject)
        domain = graph.value(subject, rdfs_ns.domain)
        range_ = graph.value(subject, rdfs_ns.range)
        if domain is None or range_ is None:
            notes.append(f"OWL: relation {name} needs rdfs:domain and rdfs:range; ignored")
            continue
        if name in seen_relations:
            notes.append(f"OWL: two relations share the name {name}; using the first")
            continue
        seen_relations.add(name)
        functional = (subject, rdf_ns.type, owl_ns.FunctionalProperty) in graph
        relations.append(
            OwlRelation(
                name=name,
                domain=_local(domain),
                range=_local(range_),
                cardinality="one" if functional else "many",
                description=_text(graph.value(subject, rdfs_ns.comment)),
                table=_text(graph.value(subject, oc.table)) or None,
                target=_text(graph.value(subject, oc.target)) or None,
            )
        )

    return OwlSchema(types=tuple(types), relations=tuple(relations), notes=tuple(notes))


def _required_properties(graph: Any, cls: Any, rdf: Any, rdfs: Any, owl: Any) -> set[str]:
    """Property names with ``owl:minCardinality >= 1`` on this class."""
    required: set[str] = set()
    for restriction in graph.objects(cls, rdfs.subClassOf):
        if (restriction, rdf.type, owl.Restriction) not in graph:
            continue
        prop = graph.value(restriction, owl.onProperty)
        minimum = graph.value(restriction, owl.minCardinality)
        if prop is None or minimum is None:
            continue
        try:
            if int(minimum) >= 1:
                required.add(_local(prop))
        except (TypeError, ValueError):
            continue
    return required


def _local(term: Any) -> str:
    value = str(term)
    if "#" in value:
        return value.rsplit("#", 1)[1]
    return value.rstrip("/").rsplit("/", 1)[-1]


def _text(term: Any) -> str:
    return "" if term is None else " ".join(str(term).split())


def _rdflib() -> Any:
    try:
        import rdflib
    except ImportError:
        raise OwlError(
            "reading OWL/Turtle needs rdflib; install it with `uv sync --extra trustgraph`"
        ) from None
    return rdflib


# -- merge ----------------------------------------------------------------------------


def merge_into_draft(draft: dict[str, Any], owl: OwlSchema) -> tuple[dict[str, Any], list[str]]:
    """Apply an OWL vocabulary to a deterministic draft; never invent mappings.

    Classes and properties are matched by the ``oc:table`` / ``oc:column``
    annotations when present, then by name. A class with no table, or a relation
    with no mapping, is reported and left out: it could not build entities
    without a mapping a person must add.
    """
    merged = copy.deepcopy(draft)
    types = merged.get("types")
    relations = merged.get("relations")
    mappings = merged.get("mappings")
    if not isinstance(types, dict) or not isinstance(relations, dict):
        raise OwlError("the draft has no types or relations")
    if not isinstance(mappings, list):
        mappings = []
        merged["mappings"] = mappings

    notes = list(owl.notes)
    table_to_mapping: dict[str, dict[str, Any]] = {}
    for mapping in mappings:
        if isinstance(mapping, dict) and isinstance(mapping.get("table"), str):
            table_to_mapping[mapping["table"]] = mapping

    renames: dict[str, str] = {}
    matched: list[tuple[OwlType, str]] = []
    taken = set(types)
    claimed: set[str] = set()
    for owl_type in owl.types:
        old: str | None = None
        if owl_type.table:
            mapping = table_to_mapping.get(owl_type.table)
            if mapping is None:
                notes.append(
                    f"OWL: class {owl_type.name} maps table {owl_type.table!r}, "
                    "which is not drafted; ignored"
                )
                continue
            if owl_type.table in claimed:
                notes.append(f"OWL: two classes claim table {owl_type.table}; using the first")
                continue
            entity = mapping.get("entity")
            old = entity.get("type") if isinstance(entity, dict) else None
            if not isinstance(old, str) or old not in types:
                notes.append(f"OWL: class {owl_type.name} has an unknown drafted type; ignored")
                continue
            claimed.add(owl_type.table)
        elif owl_type.name in types:
            old = owl_type.name
        else:
            notes.append(
                f"OWL: class {owl_type.name} has no table mapping; ignored "
                "(add it to a mapping to build entities)"
            )
            continue

        if owl_type.name != old:
            if not _NAME_RE.fullmatch(owl_type.name):
                notes.append(f"OWL: invalid type name {owl_type.name!r} ignored")
                continue
            if owl_type.name in taken:
                notes.append(f"OWL: type rename {old} -> {owl_type.name} collides; ignored")
                continue
            renames[old] = owl_type.name
            taken.discard(old)
            taken.add(owl_type.name)
        matched.append((owl_type, old))

    _apply_type_renames(merged, renames, notes)

    for owl_type, old in matched:
        name = renames.get(old, old)
        tdef = types.get(name)
        if not isinstance(tdef, dict):
            continue
        if owl_type.description:
            tdef["description"] = owl_type.description
        properties = tdef.get("properties")
        if not isinstance(properties, dict):
            properties = {}
            tdef["properties"] = properties
        mapping = _mapping_for(owl_type.table, name, table_to_mapping, mappings)
        entity = mapping.get("entity") if isinstance(mapping, dict) else None
        columns = entity.get("properties") if isinstance(entity, dict) else None
        if not isinstance(columns, dict):
            columns = {}
        column_to_property = {
            str(column): str(prop) for prop, column in columns.items() if isinstance(column, str)
        }
        for owl_property in owl_type.properties:
            target = column_to_property.get(owl_property.column or "")
            if target is None and owl_property.name in properties:
                target = owl_property.name
            if target is None or target not in properties:
                notes.append(
                    f"OWL: property {name}.{owl_property.name} is not mapped to a column; ignored"
                )
                continue
            new_name = owl_property.name
            if new_name != target:
                if not _NAME_RE.fullmatch(new_name):
                    notes.append(f"OWL: invalid property name {name}.{new_name} ignored")
                    continue
                if new_name in properties:
                    notes.append(
                        f"OWL: property rename {name}.{target} -> {new_name} collides; ignored"
                    )
                    continue
                properties[new_name] = properties.pop(target)
                if isinstance(entity, dict) and target in columns:
                    columns[new_name] = columns.pop(target)
                    column_to_property[columns[new_name]] = new_name
                notes.append(f"OWL renamed property {name}.{target} to {new_name}")
            pdef = properties.get(new_name)
            if not isinstance(pdef, dict):
                continue
            if owl_property.description:
                pdef["description"] = owl_property.description
            if owl_property.datatype is not None:
                pdef["datatype"] = owl_property.datatype
            pdef["required"] = owl_property.required
            if owl_property.values:
                pdef["enum"] = list(owl_property.values)

    _merge_relations(merged, owl, renames, notes)

    mentions = merged.get("mentions")
    if isinstance(mentions, dict) and isinstance(mentions.get("types"), list):
        kept = [t for t in mentions["types"] if t in types]
        if len(kept) != len(mentions["types"]):
            notes.append("OWL: mention types that no longer exist were dropped")
        mentions["types"] = kept

    return merged, notes


def _mapping_for(
    table: str | None,
    type_name: str,
    table_to_mapping: dict[str, dict[str, Any]],
    mappings: list[Any],
) -> dict[str, Any] | None:
    if table is not None:
        return table_to_mapping.get(table)
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        entity = mapping.get("entity")
        if isinstance(entity, dict) and entity.get("type") == type_name:
            return mapping
    return None


def _merge_relations(
    merged: dict[str, Any],
    owl: OwlSchema,
    renames: dict[str, str],
    notes: list[str],
) -> None:
    relations = merged["relations"]
    mappings = merged["mappings"]
    types = merged["types"]

    relation_by_source: dict[tuple[str, str], str] = {}
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        table = mapping.get("table")
        for relation in mapping.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            target = relation.get("target")
            if not isinstance(target, dict):
                continue
            marker = target.get("key") or target.get("match_label")
            if isinstance(table, str) and isinstance(marker, str):
                relation_by_source[(table, marker)] = str(relation.get("predicate"))

    taken = set(relations)
    for owl_relation in owl.relations:
        old: str | None = None
        if owl_relation.table and owl_relation.target:
            old = relation_by_source.get((owl_relation.table, owl_relation.target))
        if old not in relations:
            old = owl_relation.name if owl_relation.name in relations else None
        if old is None:
            notes.append(
                f"OWL: relation {owl_relation.name} has no mapping in the drafted schema; "
                "ignored (map it to a table column to build it)"
            )
            continue
        new_name = owl_relation.name
        if new_name != old:
            if not _NAME_RE.fullmatch(new_name):
                notes.append(f"OWL: invalid relation name {new_name!r} ignored")
                continue
            if new_name in taken:
                notes.append(f"OWL: relation rename {old} -> {new_name} collides; ignored")
                continue
            relations[new_name] = relations.pop(old)
            for mapping in mappings:
                if not isinstance(mapping, dict):
                    continue
                for relation in mapping.get("relations") or []:
                    if isinstance(relation, dict) and relation.get("predicate") == old:
                        relation["predicate"] = new_name
            notes.append(f"OWL renamed relation {old} to {new_name}")
        rdef = relations.get(new_name)
        if not isinstance(rdef, dict):
            continue
        domain = renames.get(owl_relation.domain, owl_relation.domain)
        range_ = renames.get(owl_relation.range, owl_relation.range)
        if domain in types:
            rdef["domain"] = domain
        else:
            notes.append(f"OWL: relation {new_name} domain {owl_relation.domain} is unknown; kept")
        if range_ in types:
            rdef["range"] = range_
        else:
            notes.append(f"OWL: relation {new_name} range {owl_relation.range} is unknown; kept")
        if owl_relation.cardinality in ("one", "many"):
            rdef["cardinality"] = owl_relation.cardinality
        if owl_relation.description:
            rdef["description"] = owl_relation.description


def _renamed(value: Any, renames: dict[str, str]) -> Any:
    """Apply a rename map to one value; non-strings pass through unchanged."""
    return renames.get(value, value) if isinstance(value, str) else value


def _apply_type_renames(merged: dict[str, Any], renames: dict[str, str], notes: list[str]) -> None:
    if not renames:
        return
    types = merged["types"]
    for old, new in renames.items():
        types[new] = types.pop(old)
        notes.append(f"OWL renamed type {old} to {new}")
    for mapping in merged.get("mappings") or []:
        if not isinstance(mapping, dict):
            continue
        entity = mapping.get("entity")
        if isinstance(entity, dict):
            entity["type"] = _renamed(entity.get("type"), renames)
        for relation in mapping.get("relations") or []:
            target = relation.get("target") if isinstance(relation, dict) else None
            if isinstance(target, dict):
                target["type"] = _renamed(target.get("type"), renames)
    for rdef in merged["relations"].values():
        if isinstance(rdef, dict):
            rdef["domain"] = _renamed(rdef.get("domain"), renames)
            rdef["range"] = _renamed(rdef.get("range"), renames)
    mentions = merged.get("mentions")
    if isinstance(mentions, dict) and isinstance(mentions.get("types"), list):
        mentions["types"] = [renames.get(t, t) for t in mentions["types"]]
