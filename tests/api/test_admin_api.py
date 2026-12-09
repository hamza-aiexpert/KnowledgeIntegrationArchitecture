"""Admin routes: only the admin group may add files or change ACLs; all audited."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import ingest_all
from open_context.api.app import create_app
from open_context.core.config import Settings
from open_context.core.connectors.folder import FolderConnector
from open_context.core.service import ContextService

pytestmark = pytest.mark.integration

ADMIN_ROUTES = [
    ("get", "/v1/admin/access", None),
    ("post", "/v1/admin/access/preview", {"source_id": "company-docs", "version": "none"}),
    ("put", "/v1/admin/access", {"source_id": "company-docs", "version": "none"}),
    (
        "post",
        "/v1/admin/upload",
        {"source_id": "company-docs", "filename": "x.md", "content_base64": "eA=="},
    ),
]


@pytest.fixture
def service(settings: Settings) -> Iterator[ContextService]:
    svc = ContextService.from_settings(settings)
    try:
        yield svc
    finally:
        svc.close()


@pytest.fixture
def client(settings: Settings, service: ContextService) -> Iterator[TestClient]:
    with TestClient(create_app(settings, service_factory=lambda _: service)) as c:
        yield c


def _h(user: str) -> dict[str, str]:
    return {"X-OC-User": user, "X-OC-Client": "test"}


def _root(settings: Settings) -> Path:
    return Path(settings.sources[0].path)  # type: ignore[union-attr]


@pytest.mark.parametrize("user", ["alice", "bob", "carol", "dave"])
@pytest.mark.parametrize(("method", "url", "body"), ADMIN_ROUTES)
def test_non_admins_get_403_and_are_audited(
    client: TestClient,
    settings: Settings,
    user: str,
    method: str,
    url: str,
    body: dict[str, object] | None,
) -> None:
    before = sorted(p.as_posix() for p in _root(settings).rglob("*"))
    r = client.request(method, url, json=body, headers=_h(user))
    assert r.status_code == 403
    assert "company-docs" not in r.text and ".md" not in r.text  # no names leak
    assert sorted(p.as_posix() for p in _root(settings).rglob("*")) == before
    entries = client.get("/v1/audit?limit=3", headers=_h(user)).json()
    assert any(e["status"] == "forbidden" and e["action"].startswith("admin_") for e in entries)


def test_unknown_user_gets_401(client: TestClient) -> None:
    assert client.get("/v1/admin/access", headers=_h("mallory")).status_code == 401


def test_overview_has_rules_but_no_content(client: TestClient) -> None:
    r = client.get("/v1/admin/access", headers=_h("admin"))
    assert r.status_code == 200
    data = r.json()
    paths = {f["path"] for f in data["folders"]}
    assert {"", "engineering", "hr", "finance"} <= paths
    assert "OC-CANARY" not in r.text  # file names and rules only, never document text
    hr = next(f for f in data["folders"] if f["path"] == "hr")
    assert hr["has_manifest"] and hr["version"] != "none"


def test_upload_is_searchable_only_by_chosen_readers_after_ingest(
    client: TestClient, settings: Settings, service: ContextService
) -> None:
    body = {
        "source_id": "company-docs",
        "folder": "facilities-new",
        "filename": "boiler_room.md",
        "content_base64": base64.b64encode(b"# Boiler room\n\nOC-CANARY-ADMIN-UPLOAD\n").decode(),
        "acl": ["group:hr"],
    }
    r = client.post("/v1/admin/upload", json=body, headers=_h("admin"))
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["path"] == "facilities-new/boiler_room.md"
    assert set(out["readers"]) == {"bob"} and out["folder_created"]
    root = _root(settings)
    acl = FolderConnector("company-docs", root).acl_for(root / out["path"])
    assert acl == ("group:hr",)
    # second upload with the same name is refused, file untouched
    again = client.post("/v1/admin/upload", json=body, headers=_h("admin"))
    assert again.status_code == 409
    entries = client.get("/v1/audit?limit=5", headers=_h("admin")).json()
    statuses = {(e["action"], e["status"]) for e in entries}
    assert ("admin_upload", "ok") in statuses and ("admin_upload", "conflict") in statuses
    ingest_all(settings)
    for user, visible in (("bob", True), ("alice", False), ("dave", False), ("admin", False)):
        hits = service.search(user, "OC-CANARY-ADMIN-UPLOAD boiler room", k=20).hits
        found = any("OC-CANARY-ADMIN-UPLOAD" in h.text for h in hits)
        assert found is visible, user


@pytest.mark.parametrize(
    "patch",
    [
        {"folder": "../outside"},
        {"filename": "../x.md"},
        {"filename": "_acl.yaml"},
        {"filename": "evil.exe"},
        {"acl": ["group:does-not-exist"]},
        {"content_base64": "%%%"},
    ],
)
def test_bad_uploads_are_422(
    client: TestClient, settings: Settings, patch: dict[str, object]
) -> None:
    body = {"source_id": "company-docs", "filename": "ok.md", "content_base64": "eA==", **patch}
    r = client.post("/v1/admin/upload", json=body, headers=_h("admin"))
    assert r.status_code == 422
    assert not (_root(settings).parent / "outside").exists()


def test_acl_preview_save_and_conflict(client: TestClient, settings: Settings) -> None:
    ov = client.get("/v1/admin/access", headers=_h("admin")).json()
    hr = next(f for f in ov["folders"] if f["path"] == "hr")
    change = {
        "source_id": "company-docs",
        "folder": "hr",
        "default": [*hr["default"], "user:alice"],
        "files": hr["file_rules"],
        "version": hr["version"],
    }
    p = client.post("/v1/admin/access/preview", json=change, headers=_h("admin"))
    assert p.status_code == 200
    changes = {c["user_id"]: c for c in p.json()["changes"]}
    assert set(changes) == {"alice"} and changes["alice"]["gains"] and not changes["alice"]["loses"]
    s = client.put("/v1/admin/access", json=change, headers=_h("admin"))
    assert s.status_code == 200, s.text
    assert s.json()["backup"] and s.json()["version"] != hr["version"]
    # the same (now stale) version is refused
    assert client.put("/v1/admin/access", json=change, headers=_h("admin")).status_code == 409
    backups = list((settings.admin.backup_dir / "company-docs" / "hr").iterdir())
    assert len(backups) == 1
