"""Ontology proposals from document chunks (no database, no model)."""

from __future__ import annotations

from typing import Any

import pytest

from open_context.core.config import Settings
from open_context.core.ontology import Ontology
from open_context.core.ontology_propose import (
    PROPOSAL_TIMEOUT_S,
    ChunkSample,
    OntologyProposalError,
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
