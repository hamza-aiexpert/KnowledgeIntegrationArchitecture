"""Propose ontology additions from newly ingested document chunks.

A local LLM reads only chunks that have not been proposed on before. The chunk
content hashes that were sent are recorded in ``ontology_proposal_state``
(migration 005), so a later poll sends only genuinely new text.

The reply is a JSON list of new entity types and relations. It is merged into
the configured ontology as a **candidate** YAML: mappings and mentions are left
untouched and the result is validated with the normal loader. A proposed type
adds vocabulary (for OWL exchange and review) but builds no graph entities
until a source table maps to it.

With ``graph.proposal.auto_apply`` the watcher also applies the additions to
the configured ontology (D60, ``apply_proposal``): add-only, validated, with a
backup of the previous file. The CLI never applies.

Document text is sent to the configured LLM, so only a local Ollama server is
accepted: ``require_local_llm`` refuses OpenAI and non-loopback URLs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import yaml
from psycopg.rows import dict_row

from open_context.core.config import Settings
from open_context.core.interfaces import LLMProvider
from open_context.core.llm import LLMError
from open_context.core.ontology import Ontology, load_ontology
from open_context.core.ontology_draft import (
    DraftResult,
    diff_with_existing,
    render_draft,
    write_draft,
)

log = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_DATATYPES = frozenset({"string", "integer", "number", "date", "boolean"})
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_TYPES = 8
_MAX_PROPERTIES = 4
_MAX_RELATIONS = 8
_MAX_DESCRIPTION_CHARS = 240
_STATE_TABLE = (
    "CREATE TABLE IF NOT EXISTS ontology_proposal_state ("
    "content_hash text PRIMARY KEY, proposed_at timestamptz NOT NULL DEFAULT now())"
)

_SYSTEM = """\
You extend a knowledge-graph ontology from documents.
Return JSON only, no markdown and no explanation.

You may ONLY propose NEW entity types and NEW relations that the text clearly
supports and that are absent from "existing". Do not repeat existing items.
Never propose tables, columns, mappings or changes to existing entries.

Reply with this shape:
{
  "types": [
    {
      "name": "TypeName",
      "description": "one factual sentence",
      "properties": [
        {"name": "property_name", "datatype": "string", "description": "one sentence"}
      ]
    }
  ],
  "relations": [
    {
      "name": "relation_name",
      "description": "one factual sentence",
      "domain": "TypeName",
      "range": "TypeName",
      "cardinality": "one"
    }
  ]
}

Rules:
- TypeName must match [A-Za-z][A-Za-z0-9_]{0,63}; property and relation names
  must be lower_snake_case and match the same pattern.
- datatype is one of: string, integer, number, date, boolean.
- domain and range must be an existing type or a type you propose here.
- cardinality is "one" or "many" (default "many").
- At most 8 types, 4 properties per type and 8 relations.
- Descriptions are one sentence of at most 20 words.
- If nothing new is supported, return {"types": [], "relations": []}.
"""


class OntologyProposalError(ValueError):
    """The proposal cannot be built, or the LLM reply is unusable."""


@dataclass(frozen=True)
class ChunkSample:
    """One chunk sent to the model."""

    chunk_id: str
    document_id: str
    title: str
    text: str
    content_hash: str


@dataclass
class ProposalResult:
    """A validated candidate ontology and what the command did."""

    data: dict[str, object]
    notes: list[str]
    existing: Ontology
    yaml_text: str
    written: Path | None
    types_added: list[str]
    relations_added: list[str]
    chunks_sent: int
    llm_model: str | None = None

    @property
    def changed(self) -> bool:
        """True if the model proposed at least one new type or relation."""
        return bool(self.types_added or self.relations_added)


def require_local_llm(settings: Settings) -> None:
    """Refuse any LLM that is not a local Ollama server, unless allowed.

    Document text is sent in the prompt, from every new document whatever its
    ACL, so by default nothing leaves the machine. ``llm.allow_remote_documents``
    (set by an admin in the Settings tab, D62) lifts this for OpenAI or a remote
    Ollama server.
    """
    if settings.llm.provider == "none":
        raise OntologyProposalError("no LLM is configured (llm.provider: none)")
    if settings.llm.allow_remote_documents:
        return  # the admin chose to send document text to this model (D62)
    if settings.llm.provider != "ollama":
        raise OntologyProposalError(
            "this reads document text; use a local Ollama server, or allow sending "
            "document text to the model in the Settings tab (llm.allow_remote_documents)"
        )
    host = urlsplit(settings.llm.ollama_url).hostname or ""
    if host not in _LOOPBACK:
        raise OntologyProposalError(
            "this needs Ollama on this machine, or llm.allow_remote_documents "
            f"(llm.ollama_url is {settings.llm.ollama_url!r})"
        )


PROPOSAL_TIMEOUT_S = 600.0
"""Proposal prompts are much larger than answer prompts; CPU inference is slow."""


def build_proposal_llm(settings: Settings) -> LLMProvider | None:
    """Local-only proposal client, with a longer timeout than interactive answers."""
    require_local_llm(settings)
    from open_context.core.llm import build_llm

    cfg = settings.llm.model_copy(
        update={
            "timeout_s": max(settings.llm.timeout_s, PROPOSAL_TIMEOUT_S),
            # JSON replies listing many types or entities are longer than answers.
            "max_output_tokens": max(settings.llm.max_output_tokens, 2000),
        }
    )
    if settings.llm.allow_remote_documents and not _is_local(settings):
        log.warning("document text is sent to %s (llm.allow_remote_documents)", _llm_host(settings))
    return build_llm(cfg)


def _llm_host(settings: Settings) -> str:
    url = (
        settings.llm.ollama_url
        if settings.llm.provider == "ollama"
        else settings.llm.openai_base_url
    )
    return urlsplit(url).hostname or "?"


def _is_local(settings: Settings) -> bool:
    return settings.llm.provider == "ollama" and _llm_host(settings) in _LOOPBACK


def parse_reply(text: str) -> dict[str, object] | None:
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


def build_prompt(existing: Ontology, samples: list[ChunkSample]) -> str:
    """JSON prompt with the current vocabulary and the new passages."""
    payload = {
        "existing": {
            "types": {
                name: {
                    "description": tdef.description,
                    "properties": {pname: pdef.datatype for pname, pdef in tdef.properties.items()},
                }
                for name, tdef in existing.types.items()
            },
            "relations": {
                name: {
                    "description": rdef.description,
                    "domain": rdef.domain,
                    "range": rdef.range,
                    "cardinality": rdef.cardinality,
                }
                for name, rdef in existing.relations.items()
            },
        },
        "documents": [{"title": sample.title, "text": sample.text} for sample in samples],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def merge_proposals(
    base: dict[str, object],
    existing: Ontology,
    reply: dict[str, object],
) -> tuple[dict[str, object], list[str], list[str], list[str]]:
    """Merge new types/relations into ``base``; never changes mappings or mentions.

    Invalid or duplicate entries are dropped with a note. The caller validates
    the result with ``Ontology.model_validate``.
    """
    data = copy.deepcopy(base)
    raw_types = data.get("types")
    if not isinstance(raw_types, dict):
        raise OntologyProposalError("the configured ontology has no 'types' mapping")
    types: dict[str, object] = raw_types
    relations_raw = data.get("relations")
    if relations_raw is None:
        relations_raw = {}
        data["relations"] = relations_raw
    if not isinstance(relations_raw, dict):
        raise OntologyProposalError("the configured ontology has a non-mapping 'relations'")
    relations: dict[str, object] = relations_raw

    notes: list[str] = []
    types_added: list[str] = []
    relations_added: list[str] = []

    proposed_types = reply.get("types")
    if isinstance(proposed_types, list):
        for item in proposed_types[:_MAX_TYPES]:
            if not isinstance(item, dict):
                notes.append("LLM: unusable type entry ignored")
                continue
            name = _name(item.get("name"))
            if name is None:
                notes.append("LLM: type with an invalid name ignored")
                continue
            if name in existing.types or name in types:
                notes.append(f"LLM: type {name!r} already exists; ignored")
                continue
            tdef: dict[str, object] = {}
            description = _description(item.get("description"))
            if description:
                tdef["description"] = description
            properties = _properties(item.get("properties"), notes)
            if properties:
                tdef["properties"] = properties
            types[name] = tdef
            types_added.append(name)

    proposed_relations = reply.get("relations")
    if isinstance(proposed_relations, list):
        known_types = set(types)
        for item in proposed_relations[:_MAX_RELATIONS]:
            if not isinstance(item, dict):
                notes.append("LLM: unusable relation entry ignored")
                continue
            name = _name(item.get("name"))
            if name is None:
                notes.append("LLM: relation with an invalid name ignored")
                continue
            if name in existing.relations or name in relations:
                notes.append(f"LLM: relation {name!r} already exists; ignored")
                continue
            domain = _type_ref(item.get("domain"))
            rng = _type_ref(item.get("range"))
            if domain is None or domain not in known_types:
                notes.append(f"LLM: relation {name!r} has an unknown domain; ignored")
                continue
            if rng is None or rng not in known_types:
                notes.append(f"LLM: relation {name!r} has an unknown range; ignored")
                continue
            rdef: dict[str, object] = {"domain": domain, "range": rng}
            description = _description(item.get("description"))
            if description:
                rdef["description"] = description
            if item.get("cardinality") == "one":
                rdef["cardinality"] = "one"
            relations[name] = rdef
            relations_added.append(name)

    return data, notes, types_added, relations_added


def propose_from_settings(
    settings: Settings,
    llm: LLMProvider,
    *,
    out: Path | None = None,
    force: bool = False,
    max_chunks: int | None = None,
    max_chars: int | None = None,
    include_all: bool = False,
) -> ProposalResult:
    """Read new chunks, ask ``llm``, and write a validated candidate YAML.

    Never applies the candidate and never touches the configured ontology.
    Chunks are marked as proposed only after a draft is produced (or when the
    model proposed nothing).
    """
    path = settings.graph.ontology
    if path is None:
        raise OntologyProposalError("no ontology configured (graph.ontology)")
    existing = load_ontology(path, settings)
    try:
        base: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise OntologyProposalError(
            f"cannot read the configured ontology ({type(e).__name__})"
        ) from None
    if not isinstance(base, dict):
        raise OntologyProposalError("the configured ontology is not a YAML mapping")

    cfg = settings.graph.proposal
    limit_chunks = max_chunks or cfg.max_chunks
    limit_chars = max_chars or cfg.max_chars
    samples, hashes = _read_chunks(
        settings.database.url,
        limit_chunks=limit_chunks,
        max_chars=limit_chars,
        include_all=include_all,
    )
    if not samples:
        return ProposalResult(
            data=base,
            notes=["no new chunks since the last proposal"],
            existing=existing,
            yaml_text="",
            written=None,
            types_added=[],
            relations_added=[],
            chunks_sent=0,
            llm_model=None,
        )

    prompt = build_prompt(existing, samples)
    try:
        raw = llm.complete(_SYSTEM, prompt)
    except LLMError as e:
        raise OntologyProposalError(f"LLM proposal failed: {e}") from None
    reply = parse_reply(raw)
    if reply is None:
        raise OntologyProposalError("LLM reply was not JSON; no draft written")

    data, notes, types_added, relations_added = merge_proposals(base, existing, reply)
    try:
        Ontology.model_validate(data).check_sources(settings)
    except ValueError as e:
        raise OntologyProposalError(f"proposed ontology does not validate: {e}") from None

    if types_added:
        notes.append(
            f"{len(types_added)} proposed type(s) have no table mapping; "
            "they build no graph entities until a source table maps to them"
        )
    yaml_text = render_draft(data, origin="oc ontology propose (local Ollama)")

    written: Path | None = None
    if types_added or relations_added:
        target = out or cfg.out or path.with_name("ontology.proposed.yaml")
        draft = DraftResult(
            data=data,
            notes=notes,
            sources=[],
            tables=0,
            existing=existing,
            yaml_text=yaml_text,
        )
        written = write_draft(draft, target, force=force)

    _mark_proposed(settings.database.url, hashes)
    return ProposalResult(
        data=data,
        notes=notes,
        existing=existing,
        yaml_text=yaml_text,
        written=written,
        types_added=types_added,
        relations_added=relations_added,
        chunks_sent=len(samples),
        llm_model=llm.model_id,
    )


def _read_chunks(
    url: str,
    *,
    limit_chunks: int,
    max_chars: int,
    include_all: bool,
) -> tuple[list[ChunkSample], list[str]]:
    """New chunks, capped by count and characters, plus the hashes to record."""
    query = (
        "SELECT c.id, c.document_id, c.text, c.content_hash, d.title "
        "FROM chunks c JOIN documents d ON d.id = c.document_id "
    )
    if not include_all:
        query += (
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM ontology_proposal_state s "
            "WHERE s.content_hash = c.content_hash) "
        )
    query += "ORDER BY c.source_modified_at DESC, c.document_id, c.ordinal LIMIT %s"
    try:
        with psycopg.connect(url, row_factory=dict_row) as conn:
            conn.execute(_STATE_TABLE)
            rows = conn.execute(query, (limit_chunks,)).fetchall()
    except psycopg.Error as e:
        raise OntologyProposalError(
            f"cannot read chunks ({type(e).__name__}); has `oc ingest` run?"
        ) from None

    samples: list[ChunkSample] = []
    hashes: list[str] = []
    seen: set[str] = set()
    used_chars = 0
    for row in rows:
        text = str(row["text"]).strip()
        content_hash = str(row["content_hash"])
        if not text or content_hash in seen:
            continue
        remaining = max_chars - used_chars
        if remaining <= 0:
            break
        if len(text) > remaining:
            text = text[: max(remaining - 1, 1)].rstrip() + "\u2026"
        samples.append(
            ChunkSample(
                chunk_id=str(row["id"]),
                document_id=str(row["document_id"]),
                title=str(row["title"]),
                text=text,
                content_hash=content_hash,
            )
        )
        hashes.append(content_hash)
        seen.add(content_hash)
        used_chars += len(text)
    return samples, hashes


def _mark_proposed(url: str, hashes: list[str]) -> None:
    if not hashes:
        return
    try:
        with psycopg.connect(url) as conn:
            conn.execute(_STATE_TABLE)
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO ontology_proposal_state (content_hash) VALUES (%s) "
                    "ON CONFLICT DO NOTHING",
                    [(h,) for h in hashes],
                )
    except psycopg.Error as e:
        raise OntologyProposalError(
            f"the draft was written but the proposal state could not be saved ({type(e).__name__})"
        ) from None


@dataclass(frozen=True)
class AppliedProposal:
    """Where the additions were written and where the previous file was kept."""

    path: Path
    backup: Path
    types_added: list[str]
    relations_added: list[str]


def apply_proposal(settings: Settings, result: ProposalResult) -> AppliedProposal | None:
    """Add the proposed types and relations to the configured ontology file (D60).

    Add-only: existing types, relations, mappings and mentions are never changed
    or removed, and comments in the file are kept (the new entries are inserted
    as text at the end of the ``types:`` and ``relations:`` sections). The result
    is validated with the normal loader before it replaces the file atomically,
    and the previous file is copied to ``graph.proposal.backup_dir`` first.
    Returns None if there is nothing to add.
    """
    path = settings.graph.ontology
    if path is None:
        raise OntologyProposalError("no ontology configured (graph.ontology)")
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    current = load_ontology(path, settings)
    proposed_types = result.data.get("types")
    proposed_relations = result.data.get("relations")
    if not isinstance(proposed_types, dict) or not isinstance(proposed_relations, dict):
        raise OntologyProposalError("the proposal has no types or relations mapping")
    new_types = {n: proposed_types[n] for n in result.types_added if n not in current.types}
    new_relations = {
        n: proposed_relations[n] for n in result.relations_added if n not in current.relations
    }
    if not new_types and not new_relations:
        return None

    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    if new_types:
        lines = _insert_entries(lines, "types", new_types)
    if new_relations:
        lines = _insert_entries(lines, "relations", new_relations)
    updated = newline.join(lines)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    tmp = path.with_name(f".{path.name}.{stamp}.tmp")
    try:
        tmp.write_text(updated, encoding="utf-8", newline="")
        try:
            check = load_ontology(tmp, settings)
        except Exception as e:
            raise OntologyProposalError(
                f"the updated ontology does not validate ({type(e).__name__}); not applied"
            ) from None
        expected_types = set(current.types) | set(new_types)
        expected_relations = set(current.relations) | set(new_relations)
        if (
            set(check.types) != expected_types
            or set(check.relations) != expected_relations
            or len(check.mappings) != len(current.mappings)
            or check.mentions != current.mentions
        ):
            raise OntologyProposalError("the updated ontology changed more than the additions")
        if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(raw).digest():
            raise OntologyProposalError("the ontology file changed meanwhile; not applied")
        backup_dir = settings.graph.proposal.backup_dir
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{path.stem}.{stamp}{path.suffix}"
        shutil.copy2(path, backup)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return AppliedProposal(path, backup, list(new_types), list(new_relations))


def _insert_entries(lines: list[str], section: str, entries: dict[str, object]) -> list[str]:
    """Insert YAML mapping entries at the end of a top-level block section.

    A missing section is appended at the end of the file. A section written in
    flow style (``types: {...}``) cannot be extended as text and is refused.
    """
    header = next(
        (i for i, line in enumerate(lines) if re.fullmatch(rf"{section}:\s*(#.*)?", line)), None
    )
    block = yaml.safe_dump(entries, sort_keys=False, allow_unicode=True, width=88).rstrip("\n")
    if header is None:
        if any(line.startswith(f"{section}:") for line in lines):
            raise OntologyProposalError(
                f"'{section}:' is not a block mapping; edit the ontology by hand"
            )
        body = lines[:]
        while body and not body[-1].strip():
            body.pop()
        return [*body, "", f"{section}:", *("  " + b for b in block.split("\n")), ""]
    end = len(lines)
    for i in range(header + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line[0].isspace() and not line.startswith("#"):
            end = i
            break
    indent = "  "
    for line in lines[header + 1 : end]:
        if line.strip() and not line.lstrip().startswith("#"):
            indent = line[: len(line) - len(line.lstrip())]
            break
    last = end
    # Back over blank lines and column-0 comments, which belong to the next section.
    while last > header + 1 and (not lines[last - 1].strip() or lines[last - 1].startswith("#")):
        last -= 1
    added = [indent + b if b else b for b in block.split("\n")]
    return [*lines[:last], *added, *lines[last:end], *lines[end:]]


def _name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name if _NAME_RE.fullmatch(name) else None


def _type_ref(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name if _NAME_RE.fullmatch(name) else None


def _description(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text[:_MAX_DESCRIPTION_CHARS].rstrip()


def _properties(value: object, notes: list[str]) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    if not isinstance(value, list):
        return out
    for item in value[:_MAX_PROPERTIES]:
        if not isinstance(item, dict):
            notes.append("LLM: unusable property entry ignored")
            continue
        name = _name(item.get("name"))
        if name is None:
            notes.append("LLM: property with an invalid name ignored")
            continue
        datatype = item.get("datatype")
        if datatype not in _DATATYPES:
            notes.append(f"LLM: property {name!r} has an unknown datatype; ignored")
            continue
        if name in out:
            continue
        pdef: dict[str, object] = {"datatype": datatype}
        description = _description(item.get("description"))
        if description:
            pdef["description"] = description
        out[name] = pdef
    return out


__all__ = [
    "ChunkSample",
    "OntologyProposalError",
    "ProposalResult",
    "build_prompt",
    "diff_with_existing",
    "merge_proposals",
    "parse_reply",
    "propose_from_settings",
    "require_local_llm",
]
