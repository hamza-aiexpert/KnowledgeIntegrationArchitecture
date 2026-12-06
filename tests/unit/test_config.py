from pathlib import Path

import pytest

from open_context.core.config import load_settings

YAML = """
database: {url: "postgresql://u:secret@h:5432/db"}
identity: {directory: users.yaml}
sources:
  - {id: docs, kind: folder, path: data/docs, stale_after_days: 30}
  - {id: other, kind: folder, path: /abs/other}
"""


def test_relative_paths_resolve_against_config_dir(tmp_path: Path) -> None:
    cfg = tmp_path / "conf" / "c.yaml"
    cfg.parent.mkdir()
    cfg.write_text(YAML)
    s = load_settings(cfg)
    assert s.sources[0].path == (cfg.parent / "data/docs").resolve()
    assert s.identity.directory == (cfg.parent / "users.yaml").resolve()
    assert s.stale_after_days(s.sources[0]) == 30
    assert s.stale_after_days(s.sources[1]) == s.freshness.default_stale_after_days


def test_env_overrides_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text(YAML)
    monkeypatch.setenv("OC_DATABASE_URL", "postgresql://x:topsecret@db:5432/oc")
    monkeypatch.setenv("OC_EMBEDDING_PROVIDER", "fake")
    s = load_settings(cfg)
    assert s.database.url.endswith("@db:5432/oc")
    assert s.embedding.provider == "fake"
    assert "topsecret" not in str(s.redacted())


def test_duplicate_source_ids_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("sources: [{id: a, path: x}, {id: a, path: y}]")
    with pytest.raises(ValueError, match="duplicate"):
        load_settings(cfg)


def test_invalid_embedding_provider_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("{}")
    monkeypatch.setenv("OC_EMBEDDING_PROVIDER", "nope")
    with pytest.raises(ValueError):
        load_settings(cfg)


def test_missing_explicit_config_fails(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "missing.yaml")
