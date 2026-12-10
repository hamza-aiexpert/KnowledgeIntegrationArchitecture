"""The Settings tab's API (D62): admins switch the LLM; the key is never exposed."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from open_context.api.app import create_app
from open_context.core.config import (
    LLMConfig,
    Settings,
    load_settings,
    with_runtime_llm,
    write_runtime_llm,
)
from open_context.core.service import ContextService

pytestmark = pytest.mark.integration

FAKE_KEY = "sk-test-NEVER-SHOWN-123"
URL = "/v1/admin/settings/llm"


def _h(user: str) -> dict[str, str]:
    return {"X-OC-User": user, "X-OC-Client": "test"}


@pytest.fixture
def svc_settings(settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    settings.runtime_file = tmp_path / "runtime_settings.yaml"
    settings.llm = LLMConfig(provider="ollama", model="qwen2.5:7b")
    return settings


@pytest.fixture
def client(svc_settings: Settings) -> Iterator[tuple[TestClient, ContextService]]:
    svc = ContextService.from_settings(svc_settings)
    try:
        with TestClient(create_app(svc_settings, service_factory=lambda _: svc)) as c:
            yield c, svc
    finally:
        svc.close()


@pytest.mark.parametrize("user", ["alice", "carol", "dave"])
def test_only_admins_see_or_change_settings(
    client: tuple[TestClient, ContextService], svc_settings: Settings, user: str
) -> None:
    c, _ = client
    assert c.get(URL, headers=_h(user)).status_code == 403
    body = {"provider": "openai", "model": "gpt-4.1-mini", "allow_remote_documents": True}
    assert c.put(URL, json=body, headers=_h(user)).status_code == 403
    assert not svc_settings.runtime_file.exists()
    entries = c.get("/v1/audit?limit=2", headers=_h(user)).json()
    assert entries[0]["status"] == "forbidden"


def test_admin_switches_to_openai_and_back(
    client: tuple[TestClient, ContextService], svc_settings: Settings
) -> None:
    c, svc = client
    r = c.get(URL, headers=_h("admin"))
    assert r.status_code == 200 and r.json()["provider"] == "ollama"
    assert r.json()["openai_key_present"] is True and FAKE_KEY not in r.text

    body = {"provider": "openai", "model": "gpt-4.1-mini", "allow_remote_documents": True}
    r = c.put(URL, json=body, headers=_h("admin"))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["provider"] == "openai" and out["documents_leave_machine"] is True
    assert out["saved_in_ui"] is True and FAKE_KEY not in r.text
    saved = svc_settings.runtime_file.read_text("utf-8")
    assert FAKE_KEY not in saved
    assert yaml.safe_load(saved)["llm"]["provider"] == "openai"
    llm = svc._current_llm()
    assert llm is not None and llm.model_id == "openai:gpt-4.1-mini"  # no restart needed

    r = c.put(URL, json={"provider": "none", "model": "x"}, headers=_h("admin"))
    assert r.status_code == 200 and svc._current_llm() is None
    assert c.post("/v1/answer", json={"query": "leave"}, headers=_h("alice")).status_code == 503

    bad = {"provider": "openai", "model": "bad model name!"}
    assert c.put(URL, json=bad, headers=_h("admin")).status_code == 422
    audit = c.get("/v1/audit?limit=5", headers=_h("admin")).json()
    actions = [(e["action"], e["status"]) for e in audit]
    assert ("admin_set_llm_settings", "invalid") in actions
    assert ("admin_set_llm_settings", "ok") in actions


def test_runtime_file_overrides_config_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "open_context.yaml"
    cfg.write_text("llm: {provider: ollama, model: qwen2.5:7b}\n", "utf-8")
    monkeypatch.setenv("OC_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OC_LLM_MODEL", "llama3:8b")
    s = load_settings(cfg)
    assert s.llm.model == "llama3:8b" and s.runtime_file == tmp_path / "runtime_settings.yaml"

    write_runtime_llm(
        s.runtime_file,
        {"provider": "openai", "model": "gpt-4.1-mini", "allow_remote_documents": True},
    )
    s = load_settings(cfg)
    assert (s.llm.provider, s.llm.model, s.llm.allow_remote_documents) == (
        "openai",
        "gpt-4.1-mini",
        True,
    )
    assert s.configured_llm.model == "llama3:8b"  # what the tab's changes sit on

    s.runtime_file.write_text("llm: {provider: openai, model: 'bad name!'}\n", "utf-8")
    assert with_runtime_llm(s.configured_llm, s.runtime_file).model == "llama3:8b"
    s.runtime_file.write_text("::: not yaml", "utf-8")
    assert load_settings(cfg).llm.model == "llama3:8b"
