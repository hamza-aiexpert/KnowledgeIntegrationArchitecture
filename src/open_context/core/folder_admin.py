"""Admin actions on folder sources: add files and change ``_acl.yaml`` safely.

These are the only write paths into a source, and they exist so that a person
who has never seen an ``_acl.yaml`` can add a document and decide who may read
it. The service allows them only to members of ``admin.group`` (demo identity,
not authentication) and audits every call.

Safety rules:

* **Paths stay inside the source.** Folder names and file names are checked
  segment by segment and the resolved path must lie under the source root.
  Only extensions the folder source ingests are accepted; ``_acl.yaml`` and
  hidden files cannot be uploaded; an existing file is never overwritten.
* **ACLs are resolved exactly like ingestion.** Previews use ``FolderConnector``
  itself with the proposed manifest swapped in, so "who gains / who loses"
  is what the next ingest will do.
* **Other files keep their access.** Adding a rule for one file in a folder
  without its own ``_acl.yaml`` creates one whose ``default`` is the rule the
  folder already inherited (a manifest without a default would make every
  other file there visible to nobody).
* **No lost updates.** A change carries the ``version`` (hash) of the file it
  was made against and is refused if the file changed since. Writes are atomic
  (temporary file, then rename) and the replaced file is copied to
  ``admin.backup_dir`` first.
* **The ACL is written before the file.** An upload never exists, even for a
  moment, under a broader rule than the one asked for.

Ingestion is not done here: ``oc watch`` (or ``oc ingest``) picks the change up,
with all its usual fail-closed rules.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import yaml

from open_context.core.config import FolderSourceConfig, Settings
from open_context.core.connectors.folder import (
    ACL_MANIFEST,
    AclManifest,
    AclManifestError,
    FolderConnector,
)
from open_context.core.identity import IdentityDirectory
from open_context.core.models import (
    AccessOverview,
    AclChange,
    AclPreview,
    AdminFile,
    AdminFolder,
    PrincipalInfo,
    UploadRequest,
    UploadResult,
    UserAccessChange,
)
from open_context.core.parsers import SUPPORTED_EXTENSIONS, media_type_for

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()-]{0,63}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()-]{0,149}$")
MAX_DEPTH = 6
_HEADER = (
    "# Access rules for this folder (edited in the Open Context UI).\n"
    "# default: who may read files here and in subfolders without their own rules.\n"
    "# files:   exceptions for single files in this folder (replace the default).\n"
)


class AdminRequestError(ValueError):
    """The request is invalid. The message is safe to show."""


class AdminConflictError(RuntimeError):
    """The target changed or already exists. The message is safe to show."""


def manifest_text(manifest: AclManifest) -> str:
    """The ``_acl.yaml`` text for ``manifest``."""
    data: dict[str, object] = {"default": list(manifest.default)}
    if manifest.files:
        data["files"] = {k: list(v) for k, v in sorted(manifest.files.items())}
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=None)
    return _HEADER + body


def _version(raw: bytes | None) -> str:
    return "none" if raw is None else hashlib.sha256(raw).hexdigest()[:16]


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"  # dotfiles are never ingested
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class FolderAdmin:
    """Uploads and access-rule changes for the configured folder sources."""

    def __init__(self, settings: Settings, directory: IdentityDirectory) -> None:
        self._sources = {s.id: s for s in settings.sources if isinstance(s, FolderSourceConfig)}
        self._directory = directory
        self._max_bytes = settings.admin.max_upload_mb * 1024 * 1024
        self._admin_group = settings.admin.group
        self._backups = settings.admin.backup_dir
        self._lock = threading.Lock()

    # -- reading ------------------------------------------------------------------------

    def principals(self) -> list[PrincipalInfo]:
        """Every group and user that may appear in an ACL."""
        users = self._directory.list_users()
        groups = sorted({g for u in users for g in u.groups})
        out = [
            PrincipalInfo(
                id=f"group:{g}",
                kind="group",
                label=g,
                members=[u.display_name for u in users if g in u.groups],
            )
            for g in groups
        ]
        out += [
            PrincipalInfo(
                id=f"user:{u.user_id}",
                kind="user",
                label=u.display_name,
                members=[u.display_name],
            )
            for u in users
        ]
        return out

    def overview(self) -> AccessOverview:
        """All folders of all folder sources, with their rules and who may read each file."""
        folders: list[AdminFolder] = []
        for sid in sorted(self._sources):
            root = self._root(sid)
            conn = self._connector(root)
            subdirs = sorted(
                p
                for p in root.rglob("*")
                if p.is_dir() and not any(s.startswith(".") for s in p.relative_to(root).parts)
            )
            dirs = [root, *subdirs]
            for d in dirs:
                folders.append(self._folder_view(sid, root, d, conn))
        return AccessOverview(
            principals=self.principals(),
            folders=folders,
            extensions=list(SUPPORTED_EXTENSIONS),
            max_upload_bytes=self._max_bytes,
            admin_group=self._admin_group,
        )

    # -- access changes -----------------------------------------------------------------

    def preview(self, change: AclChange) -> AclPreview:
        """What ``change`` would do, per demo user, without saving anything."""
        root = self._root(change.source_id)
        folder, _ = self._folder(root, change.folder, create=False)
        new = self._proposed(root, folder, change)
        return self._diff(change.source_id, root, folder, new)

    def apply(self, change: AclChange) -> tuple[AclPreview, str, str | None]:
        """Save ``change``; returns (preview, new version, backup file name)."""
        with self._lock:
            root = self._root(change.source_id)
            folder, _ = self._folder(root, change.folder, create=False)
            _, raw = self._own_manifest(folder)
            if _version(raw) != change.version:
                raise AdminConflictError(
                    "these access rules were changed since you loaded them; reload and try again"
                )
            new = self._proposed(root, folder, change)
            preview = self._diff(change.source_id, root, folder, new)
            backup = self._write_manifest(change.source_id, root, folder, new)
            _, raw = self._own_manifest(folder)
            return preview, _version(raw), backup

    # -- uploads ------------------------------------------------------------------------

    def upload(self, req: UploadRequest) -> UploadResult:
        """Store one new file (and, if needed, its rule). Never overwrites."""
        name = req.filename.strip()
        if PurePosixPath(name.replace("\\", "/")).name != name or not _FILENAME_RE.fullmatch(name):
            raise AdminRequestError(
                "file names may use letters, digits, spaces and . _ ( ) - and must not start "
                "with a dot"
            )
        if name.lower() == ACL_MANIFEST or media_type_for(PurePosixPath(name)) is None:
            raise AdminRequestError(
                f"unsupported file type; allowed: {', '.join(SUPPORTED_EXTENSIONS)}"
            )
        try:
            data = base64.b64decode(req.content_base64, validate=True)
        except (binascii.Error, ValueError):
            raise AdminRequestError("the file content could not be read") from None
        if not data:
            raise AdminRequestError("the file is empty")
        if len(data) > self._max_bytes:
            raise AdminRequestError(
                f"the file is larger than {self._max_bytes // (1024 * 1024)} MB"
            )
        wanted = self._known(req.acl) if req.acl is not None else None
        if wanted is not None and not wanted:
            raise AdminRequestError("choose at least one group or person who may read it")

        with self._lock:
            root = self._root(req.source_id)
            folder, created = self._folder(root, req.folder, create=True)
            target = folder / name
            if target.exists():
                raise AdminConflictError(
                    "a file with this name already exists in that folder; rename the new file"
                )
            conn = self._connector(root)
            current = conn.acl_for(target)
            new_manifest: AclManifest | None = None
            if wanted is None:
                if not current:
                    raise AdminRequestError(
                        "no rule covers this folder, so nobody could read the file; "
                        "choose who may read it"
                    )
            elif tuple(wanted) != tuple(current):
                own = None if created else conn.manifest_for(folder)
                if own is not None:
                    files = dict(own.files)
                    if tuple(wanted) == tuple(own.default):
                        files.pop(name, None)
                    else:
                        files[name] = tuple(wanted)
                    new_manifest = AclManifest(default=own.default, files=files)
                else:
                    inherited, _ = self._default_rule(conn, root, folder)
                    if created or not inherited:
                        new_manifest = AclManifest(default=tuple(wanted))
                    else:  # keep the other files' access: pin the inherited default
                        new_manifest = AclManifest(
                            default=tuple(inherited), files={name: tuple(wanted)}
                        )
            if created:
                folder.mkdir(parents=True, exist_ok=False)
            if new_manifest is not None:
                self._write_manifest(req.source_id, root, folder, new_manifest)
            _atomic_write(target, data)  # after the rule, never before it
            acl = list(self._connector(root).acl_for(target))
        return UploadResult(
            source_id=req.source_id,
            path=self._rel(root, target),
            acl=acl,
            readers=self._readers(acl),
            folder_created=created,
            acl_file_changed=new_manifest is not None,
        )

    # -- helpers ------------------------------------------------------------------------

    def _root(self, source_id: str) -> Path:
        cfg = self._sources.get(source_id)
        if cfg is None:
            raise AdminRequestError("unknown folder source")
        root = cfg.path.resolve()
        if not root.is_dir():
            raise AdminRequestError("the source folder does not exist")
        return root

    def _folder(self, root: Path, folder: str, *, create: bool) -> tuple[Path, bool]:
        rel = folder.strip().replace("\\", "/").strip("/")
        parts = [p.strip() for p in rel.split("/")] if rel else []
        if len(parts) > MAX_DEPTH:
            raise AdminRequestError(f"folders can be at most {MAX_DEPTH} levels deep")
        for p in parts:
            if not _SEGMENT_RE.fullmatch(p) or set(p) <= {"."}:
                raise AdminRequestError(
                    "folder names may use letters, digits, spaces and . _ ( ) - and must not "
                    "start with a dot"
                )
        path = root.joinpath(*parts).resolve()
        if path != root and not path.is_relative_to(root):
            raise AdminRequestError("the folder must be inside the source")
        if path.is_dir():
            return path, False
        if path.exists() or not create:
            raise AdminRequestError("folder not found")
        return path, True

    @staticmethod
    def _rel(root: Path, path: Path) -> str:
        return "" if path == root else path.relative_to(root).as_posix()

    def _connector(self, root: Path) -> FolderConnector:
        return FolderConnector("admin", root)

    def _own_manifest(self, folder: Path) -> tuple[AclManifest | None, bytes | None]:
        path = folder / ACL_MANIFEST
        if not path.is_file():
            return None, None
        raw = path.read_bytes()
        try:
            data = yaml.safe_load(raw.decode("utf-8")) or {}
            return AclManifest.model_validate(data), raw
        except Exception:
            raise AdminRequestError(
                f"{path.name} in this folder is invalid; fix it by hand first"
            ) from None

    def _known(self, principals: list[str]) -> list[str]:
        known = {p.id for p in self.principals()}
        out = list(dict.fromkeys(principals))
        for p in out:
            if p not in known:
                raise AdminRequestError(f"unknown group or person: {p}")
        return out

    def _readers(self, acl: list[str] | tuple[str, ...]) -> list[str]:
        acl_set = set(acl)
        return [u.user_id for u in self._directory.list_users() if acl_set & set(u.principals)]

    def _default_rule(
        self, conn: FolderConnector, root: Path, folder: Path
    ) -> tuple[tuple[str, ...], str | None]:
        """The rule for a file in ``folder`` without its own entry, and where it is set."""
        d = folder
        while True:
            m = conn.manifest_for(d)
            if m is not None:
                return m.default, self._rel(root, d)
            if d == root:
                return (), None
            d = d.parent

    def _files(self, folder: Path, *, recursive: bool) -> list[Path]:
        it = folder.rglob("*") if recursive else folder.iterdir()
        return sorted(
            p
            for p in it
            if p.is_file()
            and p.name != ACL_MANIFEST
            and not p.name.startswith(".")
            and media_type_for(p) is not None
        )

    def _folder_view(
        self, sid: str, root: Path, folder: Path, conn: FolderConnector
    ) -> AdminFolder:
        try:
            own = conn.manifest_for(folder)
            default, default_from = self._default_rule(conn, root, folder)
            files: list[AdminFile] = []
            for f in self._files(folder, recursive=False):
                acl = list(conn.acl_for(f))
                if own is not None and f.name in own.files:
                    rule, rule_from = "file", self._rel(root, folder)
                elif default_from is None:
                    rule, rule_from = "none", None
                elif default_from == self._rel(root, folder):
                    rule, rule_from = "folder", default_from
                else:
                    rule, rule_from = "inherited", default_from
                files.append(
                    AdminFile(
                        name=f.name,
                        acl=acl,
                        rule=rule,  # type: ignore[arg-type]
                        rule_from=rule_from,
                        readers=self._readers(acl),
                    )
                )
        except AclManifestError:
            raise AdminRequestError(
                f"an _acl.yaml in source {sid} is invalid; fix it by hand first"
            ) from None
        _, raw = self._own_manifest(folder)
        return AdminFolder(
            source_id=sid,
            path=self._rel(root, folder),
            has_manifest=own is not None,
            default=list(default),
            default_from=default_from,
            file_rules={k: list(v) for k, v in (own.files if own else {}).items()},
            files=files,
            version=_version(raw),
        )

    def _proposed(self, root: Path, folder: Path, change: AclChange) -> AclManifest | None:
        if change.inherit:
            if change.default or change.files:
                raise AdminRequestError("to use the parent folder's rule, leave both lists empty")
            if folder == root:
                raise AdminRequestError(
                    "the top folder has no parent rule; choose who may read its files"
                )
            return None
        default = self._known(list(change.default))
        files: dict[str, tuple[str, ...]] = {}
        present = {p.name for p in self._files(folder, recursive=False)}
        own, _ = self._own_manifest(folder)
        # A rule for a file that is not in the folder (deleted, or not copied yet)
        # is kept exactly as stored: dropping it would let the file fall back to
        # the default, possibly a looser rule, if it comes back. It can be sent
        # back unchanged or left out, but not edited.
        kept = {k: v for k, v in (own.files if own else {}).items() if k not in present}
        for name, acl in change.files.items():
            if name not in present:
                if name in kept and tuple(acl) == tuple(kept[name]):
                    continue
                raise AdminRequestError(f"no such file in this folder: {name}")
            files[name] = tuple(self._known(list(acl)))
        files.update(kept)
        return AclManifest(default=tuple(default), files=files)

    def _diff(self, sid: str, root: Path, folder: Path, new: AclManifest | None) -> AclPreview:
        before = self._connector(root)
        after = self._connector(root)
        after.assume_manifest(folder, new)
        users = self._directory.list_users()
        gains: dict[str, list[str]] = {u.user_id: [] for u in users}
        loses: dict[str, list[str]] = {u.user_id: [] for u in users}
        files = self._files(folder, recursive=True)
        try:
            for f in files:
                old_acl, new_acl = set(before.acl_for(f)), set(after.acl_for(f))
                rel = self._rel(root, f)
                for u in users:
                    p = set(u.principals)
                    had, has = bool(old_acl & p), bool(new_acl & p)
                    if has and not had:
                        gains[u.user_id].append(rel)
                    elif had and not has:
                        loses[u.user_id].append(rel)
        except AclManifestError:
            raise AdminRequestError(
                f"an _acl.yaml in source {sid} is invalid; fix it by hand first"
            ) from None
        return AclPreview(
            source_id=sid,
            folder=self._rel(root, folder),
            changes=[
                UserAccessChange(
                    user_id=u.user_id,
                    display_name=u.display_name,
                    gains=gains[u.user_id],
                    loses=loses[u.user_id],
                )
                for u in users
                if gains[u.user_id] or loses[u.user_id]
            ],
            files_checked=len(files),
            manifest=None if new is None else manifest_text(new),
        )

    def _write_manifest(
        self, sid: str, root: Path, folder: Path, new: AclManifest | None
    ) -> str | None:
        path = folder / ACL_MANIFEST
        backup: str | None = None
        if path.is_file():
            rel = self._rel(root, folder).replace("/", "__") or "_root"
            dest = self._backups / sid / rel
            dest.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            backup = f"_acl.{stamp}.yaml"
            (dest / backup).write_bytes(path.read_bytes())
        if new is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, manifest_text(new).encode("utf-8"))
        return backup
