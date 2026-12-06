"""Cheap fingerprints that tell whether a source or the ontology changed.

* Folder: relative path, size and modification time of every file (``_acl.yaml``
  included), so a new, edited, renamed or deleted file, or an ACL change, counts.
  No file is read or parsed.
* PostgreSQL: a hash of the documents the connector would yield, from its usual
  read-only snapshot (only configured columns). Row text is hashed in memory,
  never stored or logged.
* Both include the source's own config (path, tables, columns, ACLs, staleness).

Only hex digests leave this module.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from open_context.core.config import FolderSourceConfig, Settings, SourceConfig
from open_context.core.connectors import build_connector


def folder_fingerprint(root: Path) -> str:
    """Hash of (relative path, size, mtime) for every file under ``root``."""
    h = hashlib.sha256()
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"source folder not found: {root}")
    for path in sorted(root.rglob("*")):
        if path.is_file():
            st = path.stat()
            rel = path.relative_to(root).as_posix()
            h.update(f"{rel}\x00{st.st_size}\x00{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


@contextmanager
def _quiet(name: str) -> Iterator[None]:
    # The connector warns about tables without an ACL on every snapshot; that is
    # reported by the ingest itself, not on every poll.
    logger = logging.getLogger(name)
    old = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(old)


def _documents_fingerprint(settings: Settings, cfg: SourceConfig) -> str:
    h = hashlib.sha256()
    with _quiet("open_context.core.connectors.postgres"):
        for raw in build_connector(cfg).iter_documents():
            item = [
                raw.uri,
                raw.title,
                list(raw.acl),
                # "observed" times are the snapshot time: they change on every poll.
                None if raw.modified_at_basis == "observed" else raw.modified_at.isoformat(),
                [[s.location.model_dump(mode="json"), s.text] for s in raw.sections or []],
                hashlib.sha256(raw.data).hexdigest() if raw.data is not None else None,
            ]
            h.update(json.dumps(item, sort_keys=True, default=str).encode())
            h.update(b"\n")
    return h.hexdigest()


def source_fingerprint(settings: Settings, cfg: SourceConfig) -> str:
    """Fingerprint of a source's content plus its config."""
    if isinstance(cfg, FolderSourceConfig):
        data = folder_fingerprint(cfg.path)
    else:
        data = _documents_fingerprint(settings, cfg)
    config = cfg.model_dump_json() + f"|stale={settings.stale_after_days(cfg)}"
    return hashlib.sha256(f"{config}\x00{data}".encode()).hexdigest()


def ontology_fingerprint(path: Path) -> str:
    """Hash of the ontology file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()
