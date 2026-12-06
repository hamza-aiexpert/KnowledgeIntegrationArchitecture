"""Ontology: entity types, relations and how ingested rows map onto them.

The ontology file (``config/ontology.yaml``) is the schema of the knowledge graph.
Loading checks it against itself (types, relations, properties) and against the
source configuration (every mapped table and column must be ingested), so a
mistake fails at startup instead of producing a wrong graph.

Values are converted and checked again at build time (``convert_value``): a row
whose values break the ontology produces no entity, only a build issue.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from open_context.core.config import PostgresSourceConfig, Settings

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_TEMPLATE_FIELD_RE = re.compile(r"\{([^{}]*)\}")
_KEY_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

Datatype = Literal["string", "integer", "number", "date", "boolean"]
Scalar = str | int | float | bool
Name = Annotated[str, Field(pattern=_NAME_RE.pattern)]


class OntologyError(ValueError):
    """The ontology file is invalid or does not match the source configuration."""


class PropertyDef(BaseModel):
    """One typed property of an entity type."""

    datatype: Datatype = "string"
    required: bool = False
    enum: list[str] | None = None
    description: str = ""


class TypeDef(BaseModel):
    """An entity type."""

    description: str = ""
    properties: dict[Name, PropertyDef] = Field(default_factory=dict)


class RelationDef(BaseModel):
    """An allowed relation between two entity types."""

    description: str = ""
    domain: Name
    range: Name
    cardinality: Literal["one", "many"] = "many"
    """``one``: a subject has at most one object for this relation."""


class EntityMapping(BaseModel):
    """How one row becomes an entity. Templates use ``{column}`` placeholders."""

    type: Name
    key: str
    label: str
    aliases: list[str] = Field(default_factory=list)
    properties: dict[Name, str] = Field(default_factory=dict)
    """property name -> column name."""


class TargetMapping(BaseModel):
    """The object of a relation: create/merge an entity, or match one by label."""

    type: Name
    key: str | None = None
    label: str | None = None
    match_label: str | None = None

    @model_validator(mode="after")
    def _one_way(self) -> TargetMapping:
        creates = self.key is not None and self.label is not None
        matches = self.match_label is not None
        if creates == matches or (self.key is None) != (self.label is None):
            raise ValueError("target needs either key + label, or match_label")
        return self


class RelationMapping(BaseModel):
    """A relation from the row's entity to a target."""

    predicate: Name
    target: TargetMapping


class TableMapping(BaseModel):
    """Rows of one ingested table."""

    source: str
    table: str
    entity: EntityMapping
    relations: list[RelationMapping] = Field(default_factory=list)


class MentionConfig(BaseModel):
    """Which entity types are linked to passages that name them."""

    types: list[Name] = Field(default_factory=list)
    min_label_chars: Annotated[int, Field(ge=2, le=100)] = 4


class Ontology(BaseModel):
    """The whole ontology file."""

    types: dict[Name, TypeDef]
    relations: dict[Name, RelationDef] = Field(default_factory=dict)
    mappings: list[TableMapping] = Field(default_factory=list)
    mentions: MentionConfig = Field(default_factory=MentionConfig)

    @model_validator(mode="after")
    def _consistent(self) -> Ontology:
        errors: list[str] = []
        for name, rel in self.relations.items():
            for side in (rel.domain, rel.range):
                if side not in self.types:
                    errors.append(f"relation {name}: unknown type {side!r}")
        seen_tables: set[tuple[str, str]] = set()
        for m in self.mappings:
            where = f"mapping {m.source}/{m.table}"
            if (m.source, m.table) in seen_tables:
                errors.append(f"{where}: mapped twice")
            seen_tables.add((m.source, m.table))
            tdef = self.types.get(m.entity.type)
            if tdef is None:
                errors.append(f"{where}: unknown type {m.entity.type!r}")
                continue
            for prop in m.entity.properties:
                if prop not in tdef.properties:
                    errors.append(f"{where}: {m.entity.type} has no property {prop!r}")
            for prop, pdef in tdef.properties.items():
                if pdef.required and prop not in m.entity.properties:
                    errors.append(f"{where}: required property {prop!r} is not mapped")
            for r in m.relations:
                rdef = self.relations.get(r.predicate)
                if rdef is None:
                    errors.append(f"{where}: unknown relation {r.predicate!r}")
                    continue
                if rdef.domain != m.entity.type:
                    errors.append(
                        f"{where}: {r.predicate} needs subject {rdef.domain}, not {m.entity.type}"
                    )
                if rdef.range != r.target.type:
                    errors.append(
                        f"{where}: {r.predicate} needs object {rdef.range}, not {r.target.type}"
                    )
        for t in self.mentions.types:
            if t not in self.types:
                errors.append(f"mentions: unknown type {t!r}")
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def check_sources(self, settings: Settings) -> None:
        """Every mapped table must be an ingested table, every column a selected one."""
        errors: list[str] = []
        for m in self.mappings:
            where = f"mapping {m.source}/{m.table}"
            try:
                source = settings.source(m.source)
            except KeyError:
                errors.append(f"{where}: unknown source")
                continue
            if not isinstance(source, PostgresSourceConfig):
                errors.append(f"{where}: only postgres sources can be mapped")
                continue
            tables = {t.name: t for t in source.tables}
            if m.table not in tables:
                errors.append(f"{where}: table is not configured in the source")
                continue
            selected = set(tables[m.table].selected_columns)
            used = set(m.entity.properties.values())
            templates = [m.entity.key, m.entity.label, *m.entity.aliases]
            for r in m.relations:
                templates += [t for t in (r.target.key, r.target.label, r.target.match_label) if t]
            for tpl in templates:
                used.update(template_fields(tpl))
            if missing := sorted(used - selected):
                errors.append(f"{where}: columns not ingested: {missing}")
        if errors:
            raise OntologyError("; ".join(errors))


def template_fields(template: str) -> list[str]:
    """Column names used by a ``{column}`` template."""
    return _TEMPLATE_FIELD_RE.findall(template)


def render_template(template: str, values: dict[str, str]) -> str | None:
    """Fill a template from row values; None if any field is missing or empty."""
    out: list[str] = []
    pos = 0
    for m in _TEMPLATE_FIELD_RE.finditer(template):
        value = values.get(m.group(1))
        if value is None or not value.strip():
            return None
        out.append(template[pos : m.start()])
        out.append(value.strip())
        pos = m.end()
    out.append(template[pos:])
    text = "".join(out).strip()
    return text or None


def entity_id(type_name: str, key: str) -> str:
    """Stable, URL-safe entity id such as ``Product:KES-K2`` or ``Person:Priya-Nair``."""
    slug = _KEY_UNSAFE_RE.sub("-", key.strip()).strip("-")[:120]
    if not slug:
        raise ValueError("empty entity key")
    return f"{type_name}:{slug}"


def convert_value(raw: str, prop: PropertyDef) -> Scalar:
    """Convert a rendered column value to the property's datatype (ValueError if not)."""
    value = raw.strip()
    result: Scalar
    if prop.datatype == "string":
        result = value
    elif prop.datatype == "integer":
        result = int(value)
    elif prop.datatype == "number":
        result = float(value)
    elif prop.datatype == "boolean":
        if value not in ("yes", "no", "true", "false"):
            raise ValueError(f"not a boolean: {value!r}")
        result = value in ("yes", "true")
    else:  # date: plain dates and ISO datetimes (date part)
        try:
            result = date.fromisoformat(value).isoformat()
        except ValueError:
            result = datetime.fromisoformat(value).date().isoformat()
    if prop.enum is not None and str(result) not in prop.enum:
        raise ValueError(f"{value!r} is not one of {prop.enum}")
    return result


def load_ontology(path: Path, settings: Settings | None = None) -> Ontology:
    """Read and validate an ontology file (and check it against ``settings``)."""
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise OntologyError(f"cannot read ontology {path.name}: {type(e).__name__}") from None
    try:
        onto = Ontology.model_validate(raw or {})
    except ValueError as e:
        raise OntologyError(f"invalid ontology {path.name}: {e}") from None
    if settings is not None:
        onto.check_sources(settings)
    return onto
