"""Ontology proposals from document chunks (no database, no model)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from open_context.core.config import Settings
from open_context.core.ontology import Ontology, load_ontology
from open_context.core.ontology_propose import (
    PROPOSAL_TIMEOUT_S,
    ChunkSample,
    OntologyProposalError,
    ProposalResult,
    apply_proposal,
    build_prompt,
    build_proposal_llm,
    merge_proposals,
    parse_reply,
    require_local_llm,
)

_BASE: dict[str, object] = {
    "types": {
        "Product": {
            "description": "Something the company sells.",
            "properties": {"sku": {"datatype": "string", "required": True}},
        }
    },
    "relations": {},
    "mappings": [],
    "mentions": {"types": ["Product"], "min_label_chars": 4},
}


def _existing() -> Ontology:
    return Ontology.model_validate(_BASE)


def _settings(provider: str = "ollama", url: str = "http://127.0.0.1:11434") -> Settings:
    return Settings.model_validate({"llm": {"provider": provider, "ollama_url": url}})


def test_merge_adds_new_type_and_relation() -> None:
    reply: dict[str, object] = {
        "types": [
            {
                "name": "Supplier",
                "description": "A company that supplies parts.",
                "properties": [
                    {"name": "region", "datatype": "string", "description": "Sales region."}
                ],
            }
        ],
        "relations": [
            {
                "name": "supplies",
                "description": "The supplier provides the product.",
                "domain": "Supplier",
                "range": "Product",
                "cardinality": "one",
            }
        ],
    }
    data, notes, types_added, relations_added = merge_proposals(_BASE, _existing(), reply)
    onto = Ontology.model_validate(data)
    assert types_added == ["Supplier"]
    assert relations_added == ["supplies"]
    assert "Supplier" in onto.types
    assert onto.types["Supplier"].properties["region"].datatype == "string"
    assert onto.relations["supplies"].cardinality == "one"
    assert not any("ignored" in n for n in notes)
    # Existing entries and mappings are untouched.
    assert "Product" in onto.types
    assert onto.mappings == []


def test_merge_skips_existing_and_invalid_entries() -> None:
    reply: dict[str, object] = {
        "types": [
            {"name": "Product", "description": "duplicate"},
            {"name": "bad-name", "description": "invalid"},
            {
                "name": "Supplier",
                "properties": [
                    {"name": "score", "datatype": "enum"},
                    {"name": "region", "datatype": "string"},
                ],
            },
        ],
        "relations": [
            {"name": "supplies", "domain": "Supplier", "range": "Missing"},
        ],
    }
    data, notes, types_added, relations_added = merge_proposals(_BASE, _existing(), reply)
    onto = Ontology.model_validate(data)
    assert types_added == ["Supplier"]
    assert relations_added == []
    assert "region" in onto.types["Supplier"].properties
    assert "score" not in onto.types["Supplier"].properties
    assert any("already exists" in n for n in notes)
    assert any("unknown range" in n for n in notes)


def test_merge_handles_bad_shapes() -> None:
    data, notes, types_added, relations_added = merge_proposals(
        _BASE, _existing(), {"types": "nope", "relations": [1, 2]}
    )
    assert Ontology.model_validate(data)
    assert types_added == []
    assert relations_added == []
    assert notes


def test_parse_reply_accepts_json_and_fences() -> None:
    assert parse_reply('{"types": []}') == {"types": []}
    assert parse_reply('```json\n{"types": []}\n```') == {"types": []}
    assert parse_reply("[1, 2]") is None
    assert parse_reply("no json here") is None


def test_require_local_llm() -> None:
    require_local_llm(_settings())
    with pytest.raises(OntologyProposalError):
        require_local_llm(_settings(provider="openai"))
    with pytest.raises(OntologyProposalError):
        require_local_llm(_settings(provider="none"))
    with pytest.raises(OntologyProposalError):
        require_local_llm(_settings(url="http://10.0.0.5:11434"))
    # An admin may allow document text to go to a remote model (D62), never to "none".
    allowed = _settings(provider="openai")
    allowed.llm.allow_remote_documents = True
    require_local_llm(allowed)
    off = _settings(provider="none")
    off.llm.allow_remote_documents = True
    with pytest.raises(OntologyProposalError):
        require_local_llm(off)


def test_build_proposal_llm_extends_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_build(config: object) -> object:
        captured["config"] = config
        return object()

    monkeypatch.setattr("open_context.core.llm.build_llm", fake_build)
    llm = build_proposal_llm(_settings())
    assert llm is not None
    assert captured["config"].timeout_s == PROPOSAL_TIMEOUT_S
    assert PROPOSAL_TIMEOUT_S > 180


def test_build_prompt_has_vocabulary_and_documents() -> None:
    samples = [
        ChunkSample(
            chunk_id="c1",
            document_id="d1",
            title="Products",
            text="The Kestrel K2 ships from the Rotterdam depot.",
            content_hash="h1",
        )
    ]
    prompt = build_prompt(_existing(), samples)
    assert "Product" in prompt
    assert "Kestrel K2" in prompt
    assert "sku" in prompt


# -- auto-apply (D60) -------------------------------------------------------------------

_FILE = """# Sample ontology: this comment must survive.

types:
  Product:
    description: Something the company sells.  # inline comment
    properties:
      sku: {datatype: string, required: true}

relations:
  bundled_with:
    description: Sold together.
    domain: Product
    range: Product

# Mappings follow.
mappings: []

mentions:
  types: [Product]
  min_label_chars: 4
"""

_REPLY: dict[str, object] = {
    "types": [{"name": "Supplier", "description": "A parts supplier."}],
    "relations": [{"name": "supplies", "domain": "Supplier", "range": "Product"}],
}


def _applied_setup(tmp_path: Path, text: str = _FILE) -> tuple[Settings, Path]:
    path = tmp_path / "ontology.yaml"
    path.write_bytes(text.encode())
    settings = Settings.model_validate(
        {"graph": {"ontology": path, "proposal": {"backup_dir": tmp_path / "backups"}}}
    )
    return settings, path


def _proposal(path: Path, reply: dict[str, object] = _REPLY) -> ProposalResult:
    base = yaml.safe_load(path.read_text(encoding="utf-8"))
    existing = load_ontology(path)
    data, notes, types_added, relations_added = merge_proposals(base, existing, reply)
    return ProposalResult(data, notes, existing, "", None, types_added, relations_added, 1)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_apply_adds_entries_and_keeps_everything_else(tmp_path: Path, newline: str) -> None:
    settings, path = _applied_setup(tmp_path, _FILE.replace("\n", newline))
    before = load_ontology(path)
    applied = apply_proposal(settings, _proposal(path))
    assert applied is not None
    assert (applied.types_added, applied.relations_added) == (["Supplier"], ["supplies"])
    after = load_ontology(path)
    assert set(after.types) == {"Product", "Supplier"}
    assert set(after.relations) == {"bundled_with", "supplies"}
    assert after.types["Product"] == before.types["Product"]
    assert after.mentions == before.mentions and after.mappings == before.mappings
    raw = path.read_bytes().decode()
    assert "this comment must survive" in raw and "# inline comment" in raw
    assert raw.count("\r\n") == (raw.count("\n") if newline == "\r\n" else 0)
    # new entries sit inside their sections, above the next section's comment
    assert raw.index("Supplier:") < raw.index("relations:")
    assert raw.index("supplies:") < raw.index("# Mappings follow.")
    assert applied.backup.read_bytes() == _FILE.replace("\n", newline).encode()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]  # no temp left


def test_apply_with_nothing_new_changes_nothing(tmp_path: Path) -> None:
    settings, path = _applied_setup(tmp_path)
    result = _proposal(path, {"types": [], "relations": []})
    assert apply_proposal(settings, result) is None
    assert path.read_text(encoding="utf-8") == _FILE
    assert not (tmp_path / "backups").exists()


def test_apply_appends_a_missing_relations_section(tmp_path: Path) -> None:
    text = _FILE.split("relations:")[0] + "mappings: []\n"
    settings, path = _applied_setup(tmp_path, text)
    assert apply_proposal(settings, _proposal(path)) is not None
    assert set(load_ontology(path).relations) == {"supplies"}


def test_apply_refuses_a_flow_style_section(tmp_path: Path) -> None:
    text = "types: {Product: {description: Sold.}}\nrelations: {}\nmappings: []\n"
    settings, path = _applied_setup(tmp_path, text)
    with pytest.raises(OntologyProposalError, match="block mapping"):
        apply_proposal(settings, _proposal(path))
    assert path.read_text(encoding="utf-8") == text
