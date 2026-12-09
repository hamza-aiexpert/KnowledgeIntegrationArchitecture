"""Local folder connector with ``_acl.yaml`` access manifests.

ACL rules (default deny):

* Each file's ACL comes from the nearest ``_acl.yaml`` in its own folder or an
  ancestor folder (up to the source root).
* Inside a manifest, a ``files:`` entry for the file's name overrides ``default:``.
* A file with no manifest on its path gets an empty ACL: nobody can see it.

Manifest format::

    default: [group:engineering]
    files:
      postmortem.md: [group:engineering, group:executives]
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from open_context.core.models import Principal, RawDocument
from open_context.core.parsers import media_type_for

ACL_MANIFEST = "_acl.yaml"
log = logging.getLogger(__name__)


class AclManifest(BaseModel):
    """Parsed ``_acl.yaml``."""

    default: tuple[Principal, ...] = ()
    files: dict[str, tuple[Principal, ...]] = Field(default_factory=dict)


class AclManifestError(ValueError):
    """An ``_acl.yaml`` file is malformed."""


class FolderConnector:
    """Yields every supported file under ``root`` with its ACL and mtime."""

    def __init__(self, source_id: str, root: Path) -> None:
        if not root.is_dir():
            raise FileNotFoundError(f"source folder not found: {root}")
        self._source_id = source_id
        self._root = root.resolve()
        self._manifests: dict[Path, AclManifest | None] = {}

    @property
    def source_id(self) -> str:
        """See ``Connector.source_id``."""
        return self._source_id

    def _manifest(self, folder: Path) -> AclManifest | None:
        if folder not in self._manifests:
            path = folder / ACL_MANIFEST
            if path.is_file():
                try:
                    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                    self._manifests[folder] = AclManifest.model_validate(raw)
                except Exception as e:  # malformed manifest must never mean "open"
                    raise AclManifestError(f"invalid ACL manifest {path}: {e}") from e
            else:
                self._manifests[folder] = None
        return self._manifests[folder]

    def manifest_for(self, folder: Path) -> AclManifest | None:
        """The ``_acl.yaml`` of ``folder`` itself (None if it has none)."""
        return self._manifest(folder)

    def assume_manifest(self, folder: Path, manifest: AclManifest | None) -> None:
        """Resolve ACLs as if ``folder``'s ``_acl.yaml`` were ``manifest`` (for previews)."""
        self._manifests[folder] = manifest

    def acl_for(self, file: Path) -> tuple[str, ...]:
        """Resolve the ACL of ``file`` (see module docstring)."""
        folder = file.parent
        while True:
            manifest = self._manifest(folder)
            if manifest is not None:
                if folder == file.parent and file.name in manifest.files:
                    return manifest.files[file.name]
                return manifest.default
            if folder == self._root:
                return ()
            folder = folder.parent

    def iter_documents(self) -> Iterator[RawDocument]:
        """See ``Connector.iter_documents``."""
        for path in sorted(self._root.rglob("*")):
            if not path.is_file() or path.name == ACL_MANIFEST or path.name.startswith("."):
                continue
            media_type = media_type_for(path)
            if media_type is None:
                log.debug("skipping unsupported file %s", path)
                continue
            rel = path.relative_to(self._root).as_posix()
            acl = self.acl_for(path)
            if not acl:
                log.warning("no ACL manifest covers %s: it will be visible to nobody", rel)
            stat = path.stat()
            yield RawDocument(
                uri=f"file://{self._source_id}/{rel}",
                title=path.stem.replace("_", " "),
                media_type=media_type,
                modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                acl=acl,
                data=path.read_bytes(),
                metadata={"relative_path": rel, "size_bytes": stat.st_size},
            )
