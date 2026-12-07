"""Draft an ontology from the configured PostgreSQL sources.

The draft is a **candidate** file. It is validated with the normal loader and
never applied automatically: the reviewer edits it, then either merges it into
``config/ontology.yaml`` or points ``graph.ontology`` at it.

Only the schema, constraints and (optionally) column values are read. No
document is parsed, so the draft cannot invent a column that the source
configuration does not already expose. With ``--llm`` the configured model (by
default the local Ollama server) may rename existing types, properties and
relations and write descriptions; it receives schema names only, never row
values beyond sampled enums, and every suggestion is checked and dropped if it
would add, remove or collide with anything.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import yaml
from psycopg import sql
from psycopg.rows import dict_row

from open_context.core.config import PgTableConfig, PostgresSourceConfig, Settings
from open_context.core.interfaces import LLMProvider
from open_context.core.llm import LLMError
from open_context.core.ontology import (
    Ontology,
    RelationDef,
    TypeDef,
    load_ontology,
    template_fields,
)

_ENUM_COLUMNS = frozenset(
    {
        "category",
        "currency",
        "kind",
        "level",
        "plan",
        "priority",
        "role",
        "segment",
        "stage",
        "state",
        "status",
        "tier",
        "type",
    }
)
_LABEL_COLUMNS = (
    "name",
    "title",
    "label",
    "display_name",
    "full_name",
    "company",
    "sku",
    "code",
    "email",
    "slug",
)
_LONG_TEXT = frozenset({"body", "comments", "content", "description", "notes", "summary"})
_MAX_ENUM_VALUES = 12
_MAX_ENUM_CHARS = 40
_NAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9]+")
_ENUM_VALUE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _./+-]{0,39}$")
_LLM_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_LLM_DESCRIPTION_CHARS = 240
_LLM_PROMPT_CHARS = 40000
"""Refuse a prompt larger than this instead of silently truncating the schema."""

_LLM_SYSTEM = """\
You review a draft ontology for a SQL database.
The draft is JSON with "types", "relations" and "mappings".

You may ONLY:
- rename an existing type, property or relation;
- write one short description for an existing type, property or relation.

Never add, remove, merge or invent a type, property, relation, table or column.
Never change keys, labels, aliases, mappings, enums or datatypes.
Type and property names must match [A-Za-z][A-Za-z0-9_]{0,63}.
Relation names must be lower_snake_case.
Descriptions must be one factual sentence of at most 20 words.

Reply with JSON only, no markdown and no explanation:
{
  "types": {
    "<existing type>": {
      "name": "<new name or the same name>",
      "description": "<text>",
      "properties": {
        "<existing property>": {
          "name": "<new name or the same name>",
          "description": "<text>"
        }
      }
    }
  },
  "relations": {
    "<existing relation>": {
      "name": "<new name or the same name>",
      "description": "<text>"
    }
  }
}
Omit everything you would not change.
"""

_COLUMNS_SQL = """
SELECT a.attname AS name,
       format_type(COALESCE(NULLIF(t.typbasetype, 0), a.atttypid), a.atttypmod) AS pg_type,
       NOT a.attnotnull AS nullable,
       t.typtype AS type_kind,
       a.atttypid::bigint AS type_oid
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
WHERE n.nspname = %s AND c.relname = %s
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

_UNIQUE_SQL = """
SELECT i.indexrelid::bigint AS index_oid, i.indnkeyatts AS key_count,
       a.attname AS column, k.ord
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
WHERE n.nspname = %s AND c.relname = %s
  AND i.indisunique AND k.ord <= i.indnkeyatts
ORDER BY i.indexrelid, k.ord
"""

_FKS_SQL = """
SELECT con.conname AS name,
       ARRAY(
         SELECT a.attname
         FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
         JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
         ORDER BY k.ord
       ) AS columns,
       rn.nspname || '.' || rc.relname AS ref_table,
       ARRAY(
         SELECT a.attname
         FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
         JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
         ORDER BY k.ord
       ) AS ref_columns
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_class rc ON rc.oid = con.confrelid
JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE con.contype = 'f' AND n.nspname = %s AND c.relname = %s
ORDER BY con.conname
"""

_ENUM_SQL = """
SELECT e.enumlabel AS label
FROM pg_enum e
WHERE e.enumtypid = %s
ORDER BY e.enumsortorder
"""


class OntologyDraftError(ValueError):
    """The sources cannot be introspected or the draft cannot be validated."""


@dataclass(frozen=True)
class ColumnInfo:
    """One selected column as it exists in the source database."""

    name: str
    pg_type: str
    datatype: str | None
    nullable: bool
    enum_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class ForeignKeyInfo:
    """A foreign key from one configured table to another."""

    name: str
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]


@dataclass(frozen=True)
class TableInfo:
    """The selected columns, key and constraints of one configured table."""

    source: str
    table: str
    key: tuple[str, ...]
    modified_column: str | None
    where_columns: tuple[str, ...]
    columns: tuple[ColumnInfo, ...]
    fks: tuple[ForeignKeyInfo, ...]
    unique_keys: tuple[tuple[str, ...], ...]
    row_count: int | None = None


@dataclass
class DraftResult:
    """A validated candidate ontology and what the command did."""

    data: dict[str, Any]
    notes: list[str]
    sources: list[str]
    tables: int
    existing: Ontology | None = None
    yaml_text: str = ""
    llm_model: str | None = None


def draft_from_settings(
    settings: Settings,
    *,
    profile: bool = True,
    use_existing: bool = True,
    llm: LLMProvider | None = None,
) -> DraftResult:
    """Introspect every configured Postgres source and build a validated draft.

    ``llm`` (from ``--llm``) may rename and describe existing entries. It never
    sees row content, and it cannot add, remove or remap anything.
    """
    sources = [s for s in settings.sources if isinstance(s, PostgresSourceConfig)]
    if not sources:
        raise OntologyDraftError("no Postgres sources are configured")

    existing: Ontology | None = None
    if use_existing and settings.graph.ontology is not None:
        try:
            existing = load_ontology(settings.graph.ontology, settings)
        except Exception as e:
            raise OntologyDraftError(
                f"existing ontology cannot be read ({type(e).__name__}); "
                "use --ignore-existing to draft from the database only"
            ) from None

    infos: list[TableInfo] = []
    notes: list[str] = []
    for source in sources:
        dsn = os.environ.get(source.dsn_env)
        if not dsn:
            raise OntologyDraftError(
                f"source {source.id}: environment variable {source.dsn_env} is not set"
            )
        try:
            source_infos, source_notes = introspect_source(dsn, source, profile=profile)
        except psycopg.Error as e:
            raise OntologyDraftError(
                f"source {source.id}: cannot read the schema ({type(e).__name__})"
            ) from None
        infos.extend(source_infos)
        notes.extend(source_notes)

    data, draft_notes = generate_ontology(settings, infos, existing=existing)
    notes.extend(draft_notes)
    if llm is not None:
        data, llm_notes = apply_llm_suggestions(data, infos, llm)
        notes.extend(llm_notes)
    try:
        ontology = Ontology.model_validate(data)
        ontology.check_sources(settings)
    except ValueError as e:
        raise OntologyDraftError(f"draft does not validate: {e}") from None

    result = DraftResult(
        data=data,
        notes=notes,
        sources=[s.id for s in sources],
        tables=len(infos),
        existing=existing,
        llm_model=llm.model_id if llm is not None else None,
    )
    result.yaml_text = render_draft(data)
    return result


def introspect_source(
    url: str, source: PostgresSourceConfig, *, profile: bool = True
) -> tuple[list[TableInfo], list[str]]:
    """Read the configured tables from one database (read-only)."""
    notes: list[str] = []
    infos: list[TableInfo] = []
    with psycopg.connect(url, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.transaction():
            conn.execute(
                sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(source.statement_timeout_ms)
                )
            )
            for table in source.tables:
                if not table.acl:
                    notes.append(f"{table.name}: no ACL (visible to nobody); not drafted")
                    continue
                infos.append(_introspect_table(conn, source.id, table, profile, notes))
    return infos, notes


def generate_ontology(
    settings: Settings,
    infos: Sequence[TableInfo],
    *,
    existing: Ontology | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Turn introspected tables into a validated ontology dictionary."""
    builder = _DraftBuilder(settings, infos, existing)
    return builder.build()


def render_draft(data: dict[str, Any], *, origin: str = "oc ontology draft") -> str:
    """YAML text with a short review header."""
    header = (
        f"# Generated by `{origin}` from the configured Postgres sources.\n"
        "# This is a candidate, not loaded automatically. Review names, keys, labels,\n"
        "# enum values and relations; then merge it into ontology.yaml or point\n"
        "# graph.ontology at this file and restart the API.\n"
    )
    return header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


# -- optional LLM review ---------------------------------------------------------------


def apply_llm_suggestions(
    data: dict[str, Any],
    infos: Sequence[TableInfo],
    llm: LLMProvider,
) -> tuple[dict[str, Any], list[str]]:
    """Let ``llm`` rename and describe entries that already exist in the draft.

    The model receives the draft plus schema names and datatypes. It cannot add,
    remove or remap anything: unknown entries, invalid names and collisions are
    dropped with a note. A reply that is not JSON leaves the draft unchanged.
    """
    draft = copy.deepcopy(data)
    try:
        raw = llm.complete(_LLM_SYSTEM, _llm_prompt(draft, infos))
    except LLMError as e:
        raise OntologyDraftError(f"LLM suggestion failed: {e}") from None
    suggestions = _parse_llm_reply(raw)
    if suggestions is None:
        return draft, ["LLM reply was not JSON; the deterministic draft was kept"]
    notes = _apply_llm_suggestions(draft, suggestions)
    if not notes:
        notes.append("LLM proposed no changes")
    return draft, notes


def _llm_prompt(draft: dict[str, Any], infos: Sequence[TableInfo]) -> str:
    schema = [
        {
            "table": info.table,
            "key": list(info.key),
            "columns": [
                {
                    "name": col.name,
                    "pg_type": col.pg_type,
                    "datatype": col.datatype,
                    "nullable": col.nullable,
                    "enum": list(col.enum_values),
                }
                for col in info.columns
            ],
            "foreign_keys": [
                {
                    "columns": list(fk.columns),
                    "ref_table": fk.ref_table,
                    "ref_columns": list(fk.ref_columns),
                }
                for fk in info.fks
            ],
        }
        for info in infos
    ]
    prompt = json.dumps(
        {"draft": draft, "schema": schema},
        indent=2,
        sort_keys=True,
        default=str,
    )
    if len(prompt) > _LLM_PROMPT_CHARS:
        raise OntologyDraftError(
            f"schema is too large for one LLM review ({len(prompt)} characters); "
            "run without --llm or narrow the configured tables"
        )
    return prompt


def _parse_llm_reply(text: str) -> dict[str, Any] | None:
    """The JSON object in a model reply, or None if there is no usable JSON."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _apply_llm_suggestions(draft: dict[str, Any], suggestions: dict[str, Any]) -> list[str]:
    types = draft.get("types")
    if not isinstance(types, dict):
        return []
    raw_types = suggestions.get("types")
    if not isinstance(raw_types, dict):
        raw_types = {}
    raw_relations = suggestions.get("relations")
    if not isinstance(raw_relations, dict):
        raw_relations = {}

    notes: list[str] = []
    taken_types = set(types)
    type_renames: dict[str, str] = {}
    type_descriptions: dict[str, str] = {}
    property_renames: dict[tuple[str, str], str] = {}
    property_descriptions: dict[tuple[str, str], str] = {}

    for old_type, suggestion in raw_types.items():
        if old_type not in types:
            notes.append(f"LLM: unknown type {old_type!r} ignored")
            continue
        if not isinstance(suggestion, dict):
            notes.append(f"LLM: unusable suggestion for type {old_type} ignored")
            continue
        proposed = _suggestion_name(suggestion.get("name"))
        if proposed is not None and proposed != old_type:
            if not _LLM_NAME_RE.fullmatch(proposed):
                notes.append(f"LLM: invalid type name {proposed!r} ignored")
            elif proposed in taken_types:
                notes.append(f"LLM: type rename {old_type} -> {proposed} collides; ignored")
            else:
                type_renames[old_type] = proposed
                taken_types.add(proposed)
        description = _suggestion_description(suggestion.get("description"))
        if description:
            type_descriptions[old_type] = description

        raw_properties = suggestion.get("properties")
        if not isinstance(raw_properties, dict):
            continue
        tdef = types.get(old_type)
        existing_properties = tdef.get("properties") if isinstance(tdef, dict) else None
        if not isinstance(existing_properties, dict):
            if raw_properties:
                notes.append(f"LLM: type {old_type} has no mapped properties; suggestions ignored")
            continue
        taken_properties = set(existing_properties)
        for old_property, property_suggestion in raw_properties.items():
            if old_property not in existing_properties:
                notes.append(f"LLM: unknown property {old_type}.{old_property} ignored")
                continue
            if not isinstance(property_suggestion, dict):
                notes.append(
                    f"LLM: unusable suggestion for property {old_type}.{old_property} ignored"
                )
                continue
            proposed = _suggestion_name(property_suggestion.get("name"))
            if proposed is not None and proposed != old_property:
                if not _LLM_NAME_RE.fullmatch(proposed):
                    notes.append(f"LLM: invalid property name {old_type}.{proposed} ignored")
                elif proposed in taken_properties:
                    notes.append(
                        f"LLM: property rename {old_type}.{old_property} -> {proposed} "
                        "collides; ignored"
                    )
                else:
                    property_renames[(old_type, old_property)] = proposed
                    taken_properties.add(proposed)
            description = _suggestion_description(property_suggestion.get("description"))
            if description:
                property_descriptions[(old_type, old_property)] = description

    relation_defs = draft.get("relations")
    if not isinstance(relation_defs, dict):
        relation_defs = {}
    taken_relations = set(relation_defs)
    relation_renames: dict[str, str] = {}
    relation_descriptions: dict[str, str] = {}
    for old_relation, suggestion in raw_relations.items():
        if old_relation not in relation_defs:
            notes.append(f"LLM: unknown relation {old_relation!r} ignored")
            continue
        if not isinstance(suggestion, dict):
            notes.append(f"LLM: unusable suggestion for relation {old_relation} ignored")
            continue
        proposed = _suggestion_name(suggestion.get("name"))
        if proposed is not None and proposed != old_relation:
            if not _LLM_NAME_RE.fullmatch(proposed):
                notes.append(f"LLM: invalid relation name {proposed!r} ignored")
            elif proposed in taken_relations:
                notes.append(f"LLM: relation rename {old_relation} -> {proposed} collides; ignored")
            else:
                relation_renames[old_relation] = proposed
                taken_relations.add(proposed)
        description = _suggestion_description(suggestion.get("description"))
        if description:
            relation_descriptions[old_relation] = description

    # Types first, so property and relation edits use the final type name.
    for old_type, new_type in type_renames.items():
        draft["types"][new_type] = draft["types"].pop(old_type)
        notes.append(f"LLM renamed type {old_type} to {new_type}")
    if type_renames:
        for mapping in draft.get("mappings") or []:
            entity = mapping.get("entity") if isinstance(mapping, dict) else None
            if isinstance(entity, dict):
                entity["type"] = type_renames.get(entity["type"], entity["type"])
            relations = mapping.get("relations") if isinstance(mapping, dict) else None
            for relation in relations or []:
                target = relation.get("target") if isinstance(relation, dict) else None
                if isinstance(target, dict):
                    target["type"] = type_renames.get(target["type"], target["type"])
        for rdef in relation_defs.values():
            if isinstance(rdef, dict):
                rdef["domain"] = type_renames.get(rdef["domain"], rdef["domain"])
                rdef["range"] = type_renames.get(rdef["range"], rdef["range"])
        mentions = draft.get("mentions")
        if isinstance(mentions, dict) and isinstance(mentions.get("types"), list):
            mentions["types"] = [type_renames.get(t, t) for t in mentions["types"]]

    for (old_type, old_property), new_property in property_renames.items():
        type_name = type_renames.get(old_type, old_type)
        tdef = draft["types"].get(type_name)
        if isinstance(tdef, dict):
            properties = tdef.get("properties")
            if isinstance(properties, dict) and old_property in properties:
                properties[new_property] = properties.pop(old_property)
        for mapping in draft.get("mappings") or []:
            entity = mapping.get("entity") if isinstance(mapping, dict) else None
            if not isinstance(entity, dict) or entity.get("type") != type_name:
                continue
            properties = entity.get("properties")
            if isinstance(properties, dict) and old_property in properties:
                properties[new_property] = properties.pop(old_property)
        notes.append(f"LLM renamed property {type_name}.{old_property} to {new_property}")

    for old_relation, new_relation in relation_renames.items():
        draft["relations"][new_relation] = draft["relations"].pop(old_relation)
        for mapping in draft.get("mappings") or []:
            relations = mapping.get("relations") if isinstance(mapping, dict) else None
            for relation in relations or []:
                if isinstance(relation, dict) and relation.get("predicate") == old_relation:
                    relation["predicate"] = new_relation
        notes.append(f"LLM renamed relation {old_relation} to {new_relation}")

    described = 0
    for old_type, description in type_descriptions.items():
        tdef = draft["types"].get(type_renames.get(old_type, old_type))
        if isinstance(tdef, dict):
            tdef["description"] = description
            described += 1
    for (old_type, old_property), description in property_descriptions.items():
        type_name = type_renames.get(old_type, old_type)
        property_name = property_renames.get((old_type, old_property), old_property)
        tdef = draft["types"].get(type_name)
        properties = tdef.get("properties") if isinstance(tdef, dict) else None
        pdef = properties.get(property_name) if isinstance(properties, dict) else None
        if isinstance(pdef, dict):
            pdef["description"] = description
            described += 1
    for old_relation, description in relation_descriptions.items():
        relation_name = relation_renames.get(old_relation, old_relation)
        rdef = draft["relations"].get(relation_name)
        if isinstance(rdef, dict):
            rdef["description"] = description
            described += 1
    if described:
        notes.append(f"LLM wrote {described} description(s)")

    return notes


def _suggestion_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name or None


def _suggestion_description(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text[:_LLM_DESCRIPTION_CHARS].rstrip()


def write_draft(result: DraftResult, path: Path, *, force: bool = False) -> Path:
    """Write the draft; refuse to overwrite unless ``force`` is set."""
    if path.exists() and not force:
        raise OntologyDraftError(f"{path} already exists; pass --force to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.yaml_text, encoding="utf-8", newline="\n")
    return path


def diff_with_existing(existing: Ontology, data: dict[str, Any]) -> list[str]:
    """Human-readable differences between the configured ontology and the draft."""
    new = Ontology.model_validate(data)
    lines: list[str] = []
    lines.extend(_name_diff("type", set(existing.types), set(new.types)))
    lines.extend(_name_diff("relation", set(existing.relations), set(new.relations)))

    old_tables = {(m.source, m.table): m for m in existing.mappings}
    new_tables = {(m.source, m.table): m for m in new.mappings}
    lines.extend(_name_diff("mapping", set(old_tables), set(new_tables)))
    for key in sorted(set(old_tables) & set(new_tables)):
        old_m, new_m = old_tables[key], new_tables[key]
        where = f"{key[0]}/{key[1]}"
        if old_m.entity.key != new_m.entity.key:
            lines.append(f"  mapping {where}: key {old_m.entity.key!r} -> {new_m.entity.key!r}")
        if old_m.entity.label != new_m.entity.label:
            lines.append(
                f"  mapping {where}: label {old_m.entity.label!r} -> {new_m.entity.label!r}"
            )
        old_props = set(old_m.entity.properties)
        new_props = set(new_m.entity.properties)
        lines.extend(_prefix_diff(f"  mapping {where}: property", old_props, new_props))
    return lines


def _name_diff(kind: str, old: set[Any], new: set[Any]) -> list[str]:
    lines = [f"  {kind} {name} added" for name in sorted(new - old, key=str)]
    lines.extend(f"  {kind} {name} removed" for name in sorted(old - new, key=str))
    return lines


def _prefix_diff(prefix: str, old: set[str], new: set[str]) -> list[str]:
    lines = [f"{prefix} {name} added" for name in sorted(new - old)]
    lines.extend(f"{prefix} {name} removed" for name in sorted(old - new))
    return lines


# -- introspection --------------------------------------------------------------------


def _introspect_table(
    conn: psycopg.Connection[Any],
    source_id: str,
    table: PgTableConfig,
    profile: bool,
    notes: list[str],
) -> TableInfo:
    schema, name = table.name.split(".", 1)
    rows = conn.execute(_COLUMNS_SQL, (schema, name)).fetchall()
    if not rows:
        raise OntologyDraftError(f"{table.name}: table or view not found")

    by_name: dict[str, ColumnInfo] = {}
    for row in rows:
        datatype = _datatype(str(row["pg_type"]))
        enum_values: tuple[str, ...] = ()
        if row["type_kind"] == "e":
            # A native PostgreSQL enum behaves as a string with a fixed set.
            datatype = "string"
            enum_values = tuple(
                str(r["label"]) for r in conn.execute(_ENUM_SQL, (int(row["type_oid"]),))
            )
        by_name[str(row["name"])] = ColumnInfo(
            name=str(row["name"]),
            pg_type=str(row["pg_type"]),
            datatype=datatype,
            nullable=bool(row["nullable"]),
            enum_values=enum_values,
        )

    missing = [c for c in table.selected_columns if c not in by_name]
    if missing:
        raise OntologyDraftError(f"{table.name}: configured columns are missing: {missing}")

    columns = tuple(by_name[c] for c in table.selected_columns)
    unique_keys = _unique_keys(conn, schema, name)
    if tuple(table.key) not in unique_keys:
        notes.append(
            f"{table.name}: configured key {list(table.key)} is not a unique constraint "
            "(a view or an unenforced key)"
        )
    if profile:
        columns, row_count = _profile_columns(conn, table, columns, notes)
    else:
        row_count = None

    return TableInfo(
        source=source_id,
        table=table.name,
        key=tuple(table.key),
        modified_column=table.modified_column,
        where_columns=tuple(table.where_equals),
        columns=columns,
        fks=tuple(_fks(conn, schema, name)),
        unique_keys=unique_keys,
        row_count=row_count,
    )


def _unique_keys(
    conn: psycopg.Connection[Any], schema: str, table: str
) -> tuple[tuple[str, ...], ...]:
    rows = conn.execute(_UNIQUE_SQL, (schema, table)).fetchall()
    grouped: dict[int, list[str]] = {}
    expected: dict[int, int] = {}
    for row in rows:
        index_oid = int(row["index_oid"])
        grouped.setdefault(index_oid, []).append(str(row["column"]))
        expected[index_oid] = int(row["key_count"])
    return tuple(
        tuple(cols) for index_oid, cols in grouped.items() if len(cols) == expected[index_oid]
    )


def _fks(conn: psycopg.Connection[Any], schema: str, table: str) -> list[ForeignKeyInfo]:
    out: list[ForeignKeyInfo] = []
    for row in conn.execute(_FKS_SQL, (schema, table)).fetchall():
        out.append(
            ForeignKeyInfo(
                name=str(row["name"]),
                columns=tuple(str(c) for c in (row["columns"] or ())),
                ref_table=str(row["ref_table"]),
                ref_columns=tuple(str(c) for c in (row["ref_columns"] or ())),
            )
        )
    return out


def _profile_columns(
    conn: psycopg.Connection[Any],
    table: PgTableConfig,
    columns: tuple[ColumnInfo, ...],
    notes: list[str],
) -> tuple[tuple[ColumnInfo, ...], int | None]:
    candidates = [c for c in columns if _enum_candidate(c, table)]
    if not candidates:
        return columns, None

    schema, name = table.name.split(".", 1)
    parts: list[sql.Composable] = [sql.SQL("count(*) AS total")]
    for i, col in enumerate(candidates):
        parts.append(
            sql.SQL("count({col}) AS {n}, count(DISTINCT {col}) AS {d}").format(
                col=sql.Identifier(col.name),
                n=sql.Identifier(f"n{i}"),
                d=sql.Identifier(f"d{i}"),
            )
        )
    query = sql.SQL("SELECT {} FROM {}.{}").format(
        sql.SQL(", ").join(parts),
        sql.Identifier(schema),
        sql.Identifier(name),
    )
    try:
        with conn.transaction():  # savepoint: a timeout must not abort the whole introspect
            counts = conn.execute(query).fetchone()
    except psycopg.Error as e:
        notes.append(f"{table.name}: value profiling skipped ({type(e).__name__})")
        return columns, None
    if counts is None:
        return columns, None

    total = int(counts["total"])
    updated = list(columns)
    for i, col in enumerate(candidates):
        non_null = int(counts[f"n{i}"])
        distinct = int(counts[f"d{i}"])
        if non_null < 3 or distinct < 2 or distinct > _MAX_ENUM_VALUES:
            continue
        values_query = sql.SQL(
            "SELECT {col} AS value FROM {schema}.{table} "
            "WHERE {col} IS NOT NULL GROUP BY {col} ORDER BY value LIMIT %s"
        ).format(
            col=sql.Identifier(col.name),
            schema=sql.Identifier(schema),
            table=sql.Identifier(name),
        )
        try:
            with conn.transaction():
                rows = conn.execute(values_query, (_MAX_ENUM_VALUES + 1,)).fetchall()
        except psycopg.Error as e:
            notes.append(f"{table.name}.{col.name}: value sampling skipped ({type(e).__name__})")
            continue
        if len(rows) != distinct:
            continue
        values = tuple(str(r["value"]).strip() for r in rows)
        if not _looks_like_enum(values):
            continue
        updated[_index_of(updated, col.name)] = ColumnInfo(
            name=col.name,
            pg_type=col.pg_type,
            datatype=col.datatype,
            nullable=col.nullable,
            enum_values=values,
        )
    return tuple(updated), total


def _index_of(columns: Sequence[ColumnInfo], name: str) -> int:
    for i, col in enumerate(columns):
        if col.name == name:
            return i
    raise KeyError(name)


def _enum_candidate(col: ColumnInfo, table: PgTableConfig) -> bool:
    if col.datatype != "string" or col.enum_values:
        return False
    if col.name not in _ENUM_COLUMNS or col.name in table.key:
        return False
    if col.name in template_fields(table.title or ""):
        return False
    base = col.pg_type.lower().split("(", 1)[0].strip()
    return base in {"text", "character varying", "character", "citext", "name"}


def _looks_like_enum(values: Sequence[str]) -> bool:
    if len(values) < 2:
        return False
    return all(
        0 < len(value) <= _MAX_ENUM_CHARS and bool(_ENUM_VALUE_RE.fullmatch(value))
        for value in values
    )


def _datatype(pg_type: str) -> str | None:
    base = pg_type.lower().split("(", 1)[0].strip()
    if base in {"smallint", "integer", "bigint", "int2", "int4", "int8"}:
        return "integer"
    if base.startswith(("numeric", "decimal", "real", "double precision")):
        return "number"
    if base in {"boolean", "bool"}:
        return "boolean"
    if base == "date" or base.startswith("timestamp"):
        return "date"
    if base in {
        "text",
        "character",
        "character varying",
        "citext",
        "name",
        "uuid",
        "xml",
        "inet",
        "cidr",
        "macaddr",
        "time",
        "time without time zone",
        "time with time zone",
        "interval",
        "money",
    }:
        return "string"
    return None


# -- generation -----------------------------------------------------------------------


class _DraftBuilder:
    def __init__(
        self, settings: Settings, infos: Sequence[TableInfo], existing: Ontology | None
    ) -> None:
        self._settings = settings
        self._infos = {(i.source, i.table): i for i in infos}
        self._existing = existing
        self._type_defs: dict[str, dict[str, Any]] = {}
        self._relation_defs: dict[str, dict[str, Any]] = {}
        self._mappings: list[dict[str, Any]] = []
        self._type_for_table: dict[tuple[str, str], str] = {}
        self._property_columns: dict[tuple[str, str], str] = {}
        self._relation_names: set[str] = set()
        self._relation_columns: dict[str, set[str]] = {}
        self._notes: list[str] = []
        self._existing_mappings: dict[tuple[str, str], Any] = {}
        self._used_type_names: set[str] = set()

    def build(self) -> tuple[dict[str, Any], list[str]]:
        self._load_existing()
        self._assign_types()
        for info in self._infos.values():
            self._add_mapping(info)
        self._fix_required_properties()
        data: dict[str, Any] = {
            "types": self._type_defs,
            "relations": self._relation_defs,
            "mappings": self._mappings,
        }
        mentions = self._mentions()
        if mentions:
            data["mentions"] = mentions
        return data, self._notes

    def _load_existing(self) -> None:
        if self._existing is None:
            return
        for name, tdef in self._existing.types.items():
            self._type_defs[name] = _dump_type(tdef)
            self._used_type_names.add(name)
        for name, rdef in self._existing.relations.items():
            self._relation_defs[name] = _dump_relation(rdef)
            self._relation_names.add(name)
        for mapping in self._existing.mappings:
            key = (mapping.source, mapping.table)
            self._existing_mappings[key] = mapping
            if key not in self._infos:
                self._notes.append(
                    f"mapping {mapping.source}/{mapping.table}: table not found; dropped"
                )
                continue
            self._type_for_table[key] = mapping.entity.type
            fields = {c.name for c in self._infos[key].columns}
            for relation in mapping.relations:
                self._relation_columns.setdefault(mapping.entity.type, set()).update(
                    f for f in _target_fields(relation.target) if f in fields
                )

    def _assign_types(self) -> None:
        for key, info in self._infos.items():
            if key in self._type_for_table:
                continue
            type_name = _unique_type_name(info.table, self._used_type_names)
            self._used_type_names.add(type_name)
            self._type_for_table[key] = type_name
            self._type_defs[type_name] = {
                "description": f"Drafted from {info.source}/{info.table}.",
                "properties": {},
            }

    def _add_mapping(self, info: TableInfo) -> None:
        key = (info.source, info.table)
        type_name = self._type_for_table[key]
        existing = self._existing_mappings.get(key)
        fields = {c.name for c in info.columns}
        label = self._label_for(info)
        key_template = _key_template(info.key)

        if existing is not None:
            if any(f not in fields for f in template_fields(existing.entity.key)):
                self._notes.append(
                    f"{info.table}: configured key is no longer selected; using {key_template!r}"
                )
                key_template = _key_template(info.key)
            if any(f not in fields for f in template_fields(existing.entity.label)):
                self._notes.append(
                    f"{info.table}: configured label is no longer selected; using {label!r}"
                )
            else:
                label = existing.entity.label

        aliases = self._aliases(info, existing, label, key_template)
        relations: list[dict[str, Any]] = []
        properties: dict[str, str] = {}

        if existing is not None:
            properties = self._existing_properties(info, type_name, existing, fields)
            relations = self._existing_relations(info, type_name, existing, fields)
        relations.extend(self._infer_relations(info, type_name, fields, relations))

        reserved = set(template_fields(label))
        reserved.update(info.where_columns)
        if info.modified_column:
            reserved.add(info.modified_column)
        for relation in relations:
            reserved.update(template_fields(str(relation["target"].get("key") or "")))
            reserved.update(template_fields(str(relation["target"].get("label") or "")))
            reserved.update(template_fields(str(relation["target"].get("match_label") or "")))
        reserved.update(self._relation_columns.get(type_name, set()))
        reserved.update(properties.values())

        skipped_long = sorted(
            col.name for col in info.columns if col.name in _LONG_TEXT and col.name not in reserved
        )
        if skipped_long:
            self._notes.append(f"{info.table}: long-text columns not mapped: {skipped_long}")

        for col in info.columns:
            if col.name in reserved or col.name in properties.values():
                continue
            inferred = _infer_property(info, col)
            if inferred is None:
                continue
            pname, pdef = inferred
            if self._add_property(type_name, pname, col.name, pdef):
                properties[pname] = col.name

        entity: dict[str, Any] = {"type": type_name, "key": key_template, "label": label}
        if aliases:
            entity["aliases"] = aliases
        if properties:
            entity["properties"] = properties
        mapping: dict[str, Any] = {
            "source": info.source,
            "table": info.table,
            "entity": entity,
        }
        if relations:
            mapping["relations"] = relations
        self._mappings.append(mapping)

    def _label_for(self, info: TableInfo) -> str:
        names = {c.name for c in info.columns}
        existing = self._existing_mappings.get((info.source, info.table))
        if existing is not None:
            label = str(existing.entity.label)
            if all(f in names for f in template_fields(label)):
                return label
            self._notes.append(
                f"{info.table}: configured label {label!r} uses unselected columns; "
                "using an inferred label"
            )
        for candidate in _LABEL_COLUMNS:
            if candidate in names:
                return f"{{{candidate}}}"
        # The config's title is a validated template; use it when it has no
        # literal prefix that would make a poor label.
        table_cfg = self._settings.source(info.source)
        if isinstance(table_cfg, PostgresSourceConfig):
            for table in table_cfg.tables:
                if (
                    table.name == info.table
                    and table.title
                    and all(f in names for f in template_fields(table.title))
                ):
                    return table.title
        return _key_template(info.key)

    def _aliases(
        self,
        info: TableInfo,
        existing: Any,
        label: str,
        key_template: str,
    ) -> list[str]:
        fields = {c.name for c in info.columns}
        if existing is not None:
            aliases = [
                str(a)
                for a in existing.entity.aliases
                if all(f in fields for f in template_fields(str(a)))
            ]
        else:
            aliases = [key_template] if key_template != label else []
        return [a for a in dict.fromkeys(aliases) if a and a != label]

    def _existing_properties(
        self,
        info: TableInfo,
        type_name: str,
        existing: Any,
        fields: set[str],
    ) -> dict[str, str]:
        properties: dict[str, str] = {}
        for pname, column in existing.entity.properties.items():
            pname, column = str(pname), str(column)
            if column not in fields:
                self._notes.append(
                    f"{info.table}: property {pname} (column {column!r}) is not selected; dropped"
                )
                self._downgrade_required(type_name, pname)
                continue
            self._property_columns[(type_name, pname)] = column
            properties[pname] = column
            if pname not in self._type_defs[type_name].get("properties", {}):
                col = _column_by_name(info, column)
                inferred = _infer_property(info, col)
                if inferred is not None:
                    self._type_defs[type_name].setdefault("properties", {})[pname] = inferred[1]
                else:
                    self._type_defs[type_name].setdefault("properties", {})[pname] = {
                        "datatype": col.datatype or "string",
                        "description": f"Inferred from {info.table}.{col.name} ({col.pg_type}).",
                    }
        return properties

    def _existing_relations(
        self,
        info: TableInfo,
        type_name: str,
        existing: Any,
        fields: set[str],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for relation in existing.relations:
            missing = [f for f in _target_fields(relation.target) if f not in fields]
            if missing:
                self._notes.append(
                    f"{info.table}: relation {relation.predicate} uses unselected columns "
                    f"{missing}; dropped"
                )
                continue
            out.append(_dump_relation_mapping(relation))
            self._relation_columns.setdefault(type_name, set()).update(
                _target_fields(relation.target)
            )
        return out

    def _infer_relations(
        self,
        info: TableInfo,
        type_name: str,
        fields: set[str],
        existing: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        used = set(self._relation_columns.get(type_name, set()))
        targeted: set[str] = set()
        for relation in existing:
            used.update(_target_fields_dict(relation["target"]))
            targeted.add(str(relation["target"]["type"]))

        for fk in info.fks:
            target_info = self._infos.get((info.source, fk.ref_table))
            if target_info is None:
                continue
            target_type = self._type_for_table.get((target_info.source, target_info.table))
            if target_type is None:
                continue
            if not set(fk.columns) <= fields or not set(fk.ref_columns) <= {
                c.name for c in target_info.columns
            }:
                continue
            if set(fk.columns) & used:
                continue
            if set(fk.ref_columns) != set(target_info.key):
                self._notes.append(
                    f"{info.table}.{fk.name}: foreign key does not reference the configured "
                    f"key of {target_info.table}; relation skipped"
                )
                continue
            ref_to_child = dict(zip(fk.ref_columns, fk.columns, strict=True))
            child_key = tuple(ref_to_child[c] for c in target_info.key)
            key_template = _key_template(child_key)
            predicate = self._relation_name(_relation_base(fk.columns[0], target_type))
            target = {"type": target_type, "key": key_template, "label": key_template}
            self._relation_defs[predicate] = {
                "description": (
                    f"Inferred from foreign key {info.table}."
                    f"({', '.join(fk.columns)}) -> {fk.ref_table}."
                    f"({', '.join(fk.ref_columns)})."
                ),
                "domain": type_name,
                "range": target_type,
                "cardinality": "one",
            }
            out.append({"predicate": predicate, "target": target})
            used.update(fk.columns)
            used.update(_target_fields_dict(target))
            targeted.add(target_type)

        for col in info.columns:
            if col.name in used or col.datatype is None:
                continue
            for target_info in self._infos.values():
                if target_info.source != info.source or target_info.table == info.table:
                    continue
                target_type = self._type_for_table.get((target_info.source, target_info.table))
                if target_type is None:
                    continue
                target_label = self._label_for(target_info)
                label_fields = template_fields(target_label)
                singular = _singularize(target_info.table.split(".", 1)[1])
                label_match = (
                    col.datatype == "string"
                    and len(label_fields) == 1
                    and col.name == f"{singular}_{label_fields[0]}"
                )
                key_match = len(target_info.key) == 1 and col.name in {
                    f"{singular}_{target_info.key[0]}",
                    f"{singular}_key",
                }
                if not (label_match or key_match):
                    continue
                if target_type in targeted:
                    # The column names a target we already link to; do not also
                    # store it as a plain property.
                    used.add(col.name)
                    break
                predicate = self._relation_name(_relation_base(col.name, target_type))
                if label_match:
                    target = {"type": target_type, "match_label": f"{{{col.name}}}"}
                    description = (
                        f"Inferred from {info.table}.{col.name} matching "
                        f"{target_info.table} label {target_label!r}."
                    )
                else:
                    key_template = f"{{{col.name}}}"
                    target = {"type": target_type, "key": key_template, "label": key_template}
                    description = (
                        f"Inferred from {info.table}.{col.name} matching the key of "
                        f"{target_info.table}."
                    )
                self._relation_defs[predicate] = {
                    "description": description,
                    "domain": type_name,
                    "range": target_type,
                    "cardinality": "one",
                }
                out.append({"predicate": predicate, "target": target})
                used.add(col.name)
                targeted.add(target_type)
                break
        self._relation_columns[type_name] = used
        return out

    def _relation_name(self, base: str) -> str:
        name = _snake(base) or "related"
        if not name[0].isalpha():
            name = f"related_{name}"
        if name not in self._relation_names:
            self._relation_names.add(name)
            return name
        i = 2
        while f"{name}_{i}" in self._relation_names:
            i += 1
        name = f"{name}_{i}"
        self._relation_names.add(name)
        return name

    def _add_property(self, type_name: str, pname: str, column: str, pdef: dict[str, Any]) -> bool:
        owner = self._property_columns.get((type_name, pname))
        if owner is not None and owner != column:
            self._notes.append(
                f"{type_name}.{pname}: column {column!r} collides with {owner!r}; skipped"
            )
            return False
        self._property_columns[(type_name, pname)] = column
        properties = self._type_defs[type_name].setdefault("properties", {})
        properties.setdefault(pname, pdef)
        return True

    def _downgrade_required(self, type_name: str, pname: str) -> None:
        pdef = self._type_defs.get(type_name, {}).get("properties", {}).get(pname)
        if isinstance(pdef, dict) and pdef.get("required"):
            pdef["required"] = False
            self._notes.append(f"{type_name}.{pname}: required property is no longer mapped")

    def _fix_required_properties(self) -> None:
        mapped: dict[str, set[str]] = {}
        for mapping in self._mappings:
            entity = mapping["entity"]
            mapped.setdefault(str(entity["type"]), set()).update(entity.get("properties", {}))
        for type_name, tdef in self._type_defs.items():
            for pname, pdef in tdef.get("properties", {}).items():
                if (
                    isinstance(pdef, dict)
                    and pdef.get("required")
                    and pname not in mapped.get(type_name, set())
                ):
                    pdef["required"] = False
                    self._notes.append(
                        f"{type_name}.{pname}: required property is not mapped; marked optional"
                    )

    def _mentions(self) -> dict[str, Any]:
        if self._existing is not None and self._existing.mentions.types:
            kept = [t for t in self._existing.mentions.types if t in self._type_defs]
            missing = [t for t in self._existing.mentions.types if t not in self._type_defs]
            if missing:
                self._notes.append(f"mentions: unknown types dropped: {missing}")
            if kept:
                return {
                    "types": kept,
                    "min_label_chars": self._existing.mentions.min_label_chars,
                }
            return {}
        types: list[str] = []
        for mapping in self._mappings:
            type_name = str(mapping["entity"]["type"])
            label = str(mapping["entity"]["label"])
            if template_fields(label) and type_name not in types:
                types.append(type_name)
        if not types:
            return {}
        self._notes.append("mentions include every drafted type; narrow the list after review")
        return {"types": types, "min_label_chars": 4}


def _column_by_name(info: TableInfo, name: str) -> ColumnInfo:
    for col in info.columns:
        if col.name == name:
            return col
    raise KeyError(name)


def _infer_property(info: TableInfo, col: ColumnInfo) -> tuple[str, dict[str, Any]] | None:
    if col.datatype is None or col.name in _LONG_TEXT:
        return None
    if col.name == info.modified_column or col.name in info.where_columns:
        return None
    if col.name in info.key and (
        col.name == "id" or col.name.endswith("_id") or col.datatype == "integer"
    ):
        return None
    pname = _property_name(col.name)
    pdef: dict[str, Any] = {"datatype": col.datatype}
    if not col.nullable:
        pdef["required"] = True
    if col.enum_values:
        pdef["enum"] = list(col.enum_values)
    pdef["description"] = f"Inferred from {info.table}.{col.name} ({col.pg_type})."
    return pname, pdef


def _property_name(column: str) -> str:
    name = _NAME_UNSAFE_RE.sub("_", column).strip("_")
    if not name:
        return "value"
    if not name[0].isalpha():
        name = f"c_{name}"
    return name[:64]


def _key_template(key: Sequence[str]) -> str:
    return "-".join(f"{{{c}}}" for c in key)


def _unique_type_name(table: str, used: set[str]) -> str:
    schema, _, name = table.partition(".")
    base = _pascal(_singularize(name or table))
    if base not in used:
        return base
    prefixed = f"{_pascal(schema)}{base}" if schema else base
    if prefixed not in used:
        return prefixed
    i = 2
    while f"{prefixed}{i}" in used:
        i += 1
    return f"{prefixed}{i}"


def _pascal(value: str) -> str:
    parts = [p for p in _NAME_UNSAFE_RE.split(value) if p]
    name = "".join(p[:1].upper() + p[1:] for p in parts)
    if not name:
        return "Entity"
    if not name[0].isalpha():
        name = f"Entity{name}"
    return name[:64]


def _snake(value: str) -> str:
    return _NAME_UNSAFE_RE.sub("_", value).strip("_").lower()


def _singularize(value: str) -> str:
    word = value.lower()
    irregular = {
        "people": "person",
        "children": "child",
        "men": "man",
        "women": "woman",
    }
    if word in irregular:
        return irregular[word]
    if word.endswith("ies") and len(word) > 3:
        return f"{word[:-3]}y"
    if word.endswith("ses") and len(word) > 3:
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 1:
        return word[:-1]
    return word


def _relation_base(column: str, target_type: str) -> str:
    base = column
    for suffix in ("_id", "_key", "_name", "_code", "_slug", "_sku"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    if not base or base == "id":
        base = _snake(target_type)
    return base


def _target_fields_dict(target: dict[str, Any]) -> set[str]:
    fields: set[str] = set()
    for value in (target.get("key"), target.get("label"), target.get("match_label")):
        if value is not None:
            fields.update(template_fields(str(value)))
    return fields


def _target_fields(target: Any) -> set[str]:
    fields: set[str] = set()
    if getattr(target, "match_label", None) is not None:
        fields.update(template_fields(str(target.match_label)))
    if getattr(target, "key", None) is not None:
        fields.update(template_fields(str(target.key)))
    if getattr(target, "label", None) is not None:
        fields.update(template_fields(str(target.label)))
    return fields


def _dump_type(tdef: TypeDef) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for name, pdef in tdef.properties.items():
        data: dict[str, Any] = {"datatype": pdef.datatype}
        if pdef.required:
            data["required"] = True
        if pdef.enum is not None:
            data["enum"] = list(pdef.enum)
        if pdef.description:
            data["description"] = pdef.description
        properties[name] = data
    out: dict[str, Any] = {}
    if tdef.description:
        out["description"] = tdef.description
    if properties:
        out["properties"] = properties
    return out


def _dump_relation(rdef: RelationDef) -> dict[str, Any]:
    out: dict[str, Any] = {"domain": rdef.domain, "range": rdef.range}
    if rdef.description:
        out["description"] = rdef.description
    if rdef.cardinality != "many":
        out["cardinality"] = rdef.cardinality
    return out


def _dump_relation_mapping(relation: Any) -> dict[str, Any]:
    return {"predicate": relation.predicate, "target": _dump_target(relation.target)}


def _dump_target(target: Any) -> dict[str, Any]:
    if target.match_label is not None:
        return {"type": target.type, "match_label": target.match_label}
    assert target.key is not None and target.label is not None
    return {"type": target.type, "key": target.key, "label": target.label}
