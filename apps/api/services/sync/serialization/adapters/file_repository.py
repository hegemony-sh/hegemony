# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for file repositories."""

from __future__ import annotations

import asyncio
import logging
import posixpath
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily
from packages.core.settings import get_settings

from .....models import FileRepository, FileRepositoryFolder, Organization, StoredFile
from .....schemas import normalize_object_prefix
from .....services.storage import StorageKindValidationError, normalize_storage_config
from .....services.storage.s3 import uses_custom_credentials
from .....stored_file_fields import (
    FileFieldError,
    parse_attributes,
    parse_tags,
)
from .....tenancy import Unscoped, current_org_id
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug

logger = logging.getLogger(__name__)

# Connection settings of managed rows are owned by the deployment environment
# (re-applied from HEGEMONY_S3_* on every boot); bundles cannot override them.
_MANAGED_LOCKED_KEYS = ("kind", "endpoint_url", "bucket", "prefix", "config")


def _payload_string(
    payload: dict[str, object],
    key: str,
    fallback: str,
    *,
    none_value: str | None = None,
) -> str:
    if key not in payload:
        return fallback
    value = payload[key]
    if value is None:
        return fallback if none_value is None else none_value
    return str(value)


class FileRepositoryPayloadFile(BaseModel):
    """One bundle ``files`` entry, validated before it becomes a catalog row."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(..., min_length=1, max_length=255)
    object_key: str = Field(..., min_length=1, max_length=500)
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(..., ge=0)
    type: str = Field("file", min_length=1, max_length=50)
    folder_path: str | None = Field(None, max_length=500)
    content_type: str | None = Field(None, max_length=100)
    md5: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    sha512: str | None = Field(None, pattern=r"^[0-9a-f]{128}$")
    tags: dict[str, Any] | None = None
    attributes: dict[str, Any] | None = None


# The folder, tags and attributes a bundle entry gives its catalog row.
_RowFields = tuple[str, dict[str, str], dict[str, Any]]


def _catalog_folder(value: str) -> str:
    """Normalize a catalog folder path the way the API's own folder writes do.

    Surrounding slashes are dropped, as they are from a file's
    ``folder_path``; every other rule is the API's, and a path it refuses
    raises ``ValueError`` with its reason.
    """
    from fastapi import HTTPException

    from .....routers.repositories import normalize_folder_path

    try:
        return normalize_folder_path(value.strip().strip("/"))
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc


def _object_key_problem(key: str, prefix: str) -> str | None:
    """Why ``key`` may not be cataloged under a repository with ``prefix``, or None.

    The key must be a plain relative path that normalizes to itself (no
    ``.``/``..`` or empty segments, no backslash or NUL) and lie under the
    repository's own key prefix, so a catalog entry can only name objects the
    repository's uploads could have written.
    """
    if key.startswith("/") or any(ch in key for ch in ("\\", "\x00")):
        return "is not a relative object path"
    if any(part in {"", ".", ".."} for part in key.split("/")):
        return "is not a relative object path"
    if posixpath.normpath(key) != key:
        return "is not a relative object path"
    if prefix and not key.startswith(f"{prefix}/"):
        return f"is outside the repository's key prefix '{prefix}/'"
    return None


def _stat_objects(conn: Any, bucket: str, keys: list[str]) -> dict[str, int | None]:
    """Size of each object in ``bucket`` (None when it does not exist).

    Synchronous (boto3): callers on the event loop run it in a thread. An
    error other than "not found" propagates, so the caller can report the
    store as unreachable instead of calling every object missing.
    """
    from .....services.s3_client import head_object

    sizes: dict[str, int | None] = {}
    for key in keys:
        head = head_object(bucket, key, conn=conn)
        sizes[key] = None if head is None else int(head.get("ContentLength", -1))
    return sizes


async def _object_sizes(
    db: AsyncSession, repo: FileRepository, keys: list[str]
) -> dict[str, int | None]:
    """Size of each of ``repo``'s objects in its bucket (None when missing).

    Uses the repository's own connection (the platform's, or its credential
    refs). Raises when the store cannot be asked.
    """
    from .....services.storage.s3 import resolve_s3_connection

    conn = await resolve_s3_connection(db, repo)
    return await asyncio.to_thread(_stat_objects, conn, repo.bucket, keys)


class FileRepositoryPayload(BaseModel):
    """Internal payload shape for a file repository, accepting what the ORM stores."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    kind: str | None = None
    endpoint_url: str | None = None
    bucket: str | None = None
    prefix: str | None = None
    config: dict[str, object] | None = None
    is_default: bool = False
    files: list[FileRepositoryPayloadFile] | None = None
    folders: list[str] | None = None


class FileRepositoryAdapter(PlatformSyncAdapter):
    """Exports and applies file repositories, narrowing exports to the portable bundle
    shape.
    """

    family = PlatformSyncResourceFamily.FILE_REPOSITORY

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`FileRepositoryPayload` as this family's payload model."""
        return FileRepositoryPayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the portable :class:`FileRepositoryBundle` shape used to validate exports."""
        from .....schemas_config_exchange import FileRepositoryBundle

        return FileRepositoryBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every file repository, keyed and ordered by name."""
        rows = (
            (await db.execute(select(FileRepository).order_by(FileRepository.name.asc())))
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"file_repositories/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "kind": row.kind,
                    "endpoint_url": row.endpoint_url,
                    "bucket": row.bucket,
                    "prefix": row.prefix,
                    # Credential refs are template expressions, never resolved
                    # values, so they export verbatim (SecretBackendBundle
                    # precedent).
                    "config": dict(row.config or {}),
                    "is_default": row.is_default,
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the live file-repository payloads keyed by repository name."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    @staticmethod
    def _normalized_prefix(value: str, natural_key: str) -> str:
        try:
            return normalize_object_prefix(value)
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"File repository '{natural_key}': {exc}",
            ) from exc

    @staticmethod
    def _payload_config(
        payload: dict[str, object], fallback: dict[str, object]
    ) -> dict[str, object]:
        """Config from the payload; explicit null clears back to platform mode."""
        if "config" not in payload:
            return dict(fallback)
        value = payload["config"]
        if not isinstance(value, dict):
            return {}
        return {str(key): item for key, item in value.items()}

    async def export_catalog(self, db: AsyncSession) -> dict[str, dict[str, list[Any]]]:
        """The file catalog of every repository, keyed by repository name.

        Each value holds ``files`` (the live ``StoredFile`` rows, ordered by
        object key) and ``folders`` (the ``FileRepositoryFolder`` paths, in
        order). Metadata only: the objects stay in the bucket, and an import
        on another instance claims them only where the same objects exist.
        Not part of :meth:`export_items`, so platform sync profiles and plain
        exports keep the connection-only shape; an export asks for it.
        """
        repos = (await db.execute(select(FileRepository.id, FileRepository.name))).all()
        names = {repo_id: name for repo_id, name in repos}
        catalog: dict[str, dict[str, list[Any]]] = {
            name: {"files": [], "folders": []} for name in names.values()
        }
        files = (
            (
                await db.execute(
                    select(StoredFile)
                    .where(StoredFile.deleted_at.is_(None))
                    .order_by(StoredFile.object_key.asc())
                )
            )
            .scalars()
            .all()
        )
        for row in files:
            name = names.get(row.file_repository_id)
            if name is None:
                continue
            entry: dict[str, Any] = {
                "filename": row.filename,
                "object_key": row.object_key,
                "sha256": row.sha256.lower(),
                "size_bytes": row.size_bytes,
                "type": row.type,
            }
            if row.folder_path:
                entry["folder_path"] = row.folder_path
            if row.content_type:
                entry["content_type"] = row.content_type
            if row.md5:
                entry["md5"] = row.md5.lower()
            if row.sha512:
                entry["sha512"] = row.sha512.lower()
            # Written even when empty: an entry without them means "keep what
            # the target has", so an empty map is how clearing them travels.
            entry["tags"] = dict(row.tags or {})
            entry["attributes"] = dict(row.attributes or {})
            catalog[name]["files"].append(entry)
        folders = (
            await db.execute(
                select(FileRepositoryFolder.file_repository_id, FileRepositoryFolder.path).order_by(
                    FileRepositoryFolder.path.asc()
                )
            )
        ).all()
        for repo_id, path in folders:
            name = names.get(repo_id)
            if name is not None:
                catalog[name]["folders"].append(path)
        return catalog

    def check_payload(self, payload: dict[str, object]) -> None:
        """Refuse catalog folders the API would refuse, so a preview reports them too."""
        folders = payload.get("folders")
        for folder in folders if isinstance(folders, list) else []:
            if not isinstance(folder, str):
                continue
            try:
                _catalog_folder(folder)
            except ValueError as exc:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"File repository '{payload.get('name')}': folder '{folder}': {exc}",
                ) from exc

    @staticmethod
    async def _org_key_namespace(db: AsyncSession) -> tuple[str, str | None]:
        """The key prefix the active organization's platform-bucket objects live under.

        Returns ``(prefix, excluded)``: ``prefix`` is the organization's own
        namespace and ``excluded`` a subtree inside it that is not its own (the
        default organization's bare prefix holds every other organization's
        ``orgs/<slug>`` namespace). The same boundary the API sets on a
        repository's location for callers who are not platform admins.
        """
        from .....routers.repositories import _org_file_repository_prefix

        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            raise PlatformSyncError(
                "INTERNAL_ERROR",
                detail="Cataloging repository files requires an active organization context",
            )
        slug = await db.scalar(select(Organization.slug).where(Organization.id == org_id))
        if slug is None:
            raise PlatformSyncError(
                "INTERNAL_ERROR", detail="The active organization could not be found"
            )
        is_default_org = slug == get_settings().default_org_slug
        prefix = _org_file_repository_prefix(slug, is_default_org=is_default_org)
        if not is_default_org:
            return prefix, None
        return prefix, f"{prefix}/orgs" if prefix else "orgs"

    @staticmethod
    async def _scoped_location(
        db: AsyncSession,
        name: str,
        *,
        endpoint_url: str,
        bucket: str,
        prefix: str,
        config: dict[str, object],
    ) -> str:
        """The prefix the API would store for this location for a caller who is not a platform admin.

        The REST API's own rule (``_scope_location_for_mode``): a
        platform-credential repository must use the platform bucket, and its
        prefix is scoped into the organization's namespace (the default
        organization is kept out of the other organizations' subtree). A
        repository with its own credentials may use any location.
        """
        from fastapi import HTTPException

        from .....routers.repositories import _scope_location_for_mode
        from .....tenancy import OrgContext

        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            raise PlatformSyncError(
                "INTERNAL_ERROR",
                detail="Placing a file repository requires an active organization context",
            )
        org = (
            await db.execute(
                select(Organization.slug, Organization.name).where(Organization.id == org_id)
            )
        ).one_or_none()
        if org is None:
            raise PlatformSyncError(
                "INTERNAL_ERROR", detail="The active organization could not be found"
            )
        context = OrgContext(
            org_id=org_id,
            org_slug=org.slug,
            org_name=org.name,
            role=None,
            is_platform_admin=False,
        )
        try:
            return _scope_location_for_mode(context, endpoint_url, bucket, prefix, dict(config))
        except HTTPException as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"File repository '{name}': {exc.detail}"
            ) from exc

    @classmethod
    async def _apply_catalog_files(
        cls,
        db: AsyncSession,
        repo: FileRepository,
        payload: dict[str, object],
        *,
        platform_admin: bool,
        warnings: list[str] | None,
        location_changed: bool = False,
    ) -> None:
        """Claim existing bucket objects as catalog rows, and add catalog folders.

        Each ``files`` entry upserts a metadata-only ``StoredFile`` row for an
        object already in the repository's bucket (copied there out of band,
        or the same bucket another instance wrote), so it shows in the Files
        browser and flows can name it. Keyed on the
        (file_repository_id, object_key) uniqueness, so re-imports are
        idempotent; soft-deleted rows are restored and rows already matching
        the bundle are left untouched. ``folders`` adds the folders the
        repository lacks. Nothing is removed. Catalog data, not connection
        settings, so it applies to managed rows too.

        An entry is skipped, with a warning, when its key lies outside the
        repository's prefix, when the caller is not a platform admin and the
        key lies outside the organization's own namespace of the platform
        bucket, or when the object is not in the bucket at the size the entry
        gives. The store is asked only about entries that would change a row.
        """
        prefix = normalize_object_prefix(repo.prefix or "")
        confined = not platform_admin and not uses_custom_credentials(repo.config)
        namespace: tuple[str, str | None] | None = None

        def skip(entry: FileRepositoryPayloadFile, reason: str) -> None:
            if warnings is not None:
                warnings.append(
                    f"File repository '{repo.name}': file '{entry.object_key}' was not "
                    f"cataloged: {reason}"
                )

        folders = payload.get("folders")
        for raw in folders if isinstance(folders, list) else []:
            if not isinstance(raw, str):
                continue
            path = _catalog_folder(raw)
            if not path:
                continue
            present = await db.scalar(
                select(FileRepositoryFolder.id).where(
                    FileRepositoryFolder.file_repository_id == repo.id,
                    FileRepositoryFolder.path == path,
                )
            )
            if present is None:
                db.add(FileRepositoryFolder(id=uuid4(), file_repository_id=repo.id, path=path))

        entries = payload.get("files")
        if not isinstance(entries, list) or not entries:
            return
        now = datetime.now(UTC)
        # Keyed by object key: a key listed twice is one row, the last entry wins.
        pending: dict[str, tuple[FileRepositoryPayloadFile, _RowFields, StoredFile | None]] = {}
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            entry = FileRepositoryPayloadFile.model_validate(raw)
            problem = _object_key_problem(entry.object_key, prefix)
            if problem is None and confined:
                if repo.bucket != get_settings().s3_bucket:
                    problem = (
                        "only a platform admin may catalog objects outside the platform bucket"
                    )
                else:
                    if namespace is None:
                        namespace = await cls._org_key_namespace(db)
                    own, excluded = namespace
                    if (own and not entry.object_key.startswith(f"{own}/")) or (
                        excluded and entry.object_key.startswith(f"{excluded}/")
                    ):
                        problem = "it is outside this organization's part of the platform bucket"
            if problem is not None:
                skip(entry, f"the object key {problem}")
                continue
            existing = (
                await db.execute(
                    select(StoredFile).where(
                        StoredFile.file_repository_id == repo.id,
                        StoredFile.object_key == entry.object_key,
                    )
                )
            ).scalar_one_or_none()
            # Tags or attributes the entry leaves out keep what the row holds.
            raw_attributes: dict[str, Any] | None = (
                dict(entry.attributes) if entry.attributes is not None else None
            )
            try:
                tags = (
                    parse_tags(entry.tags)
                    if entry.tags is not None
                    else dict(existing.tags or {})
                    if existing is not None
                    else {}
                )
                attributes = (
                    parse_attributes({str(key): value for key, value in raw_attributes.items()})
                    if raw_attributes is not None
                    else dict(existing.attributes or {})
                    if existing is not None
                    else {}
                )
            except FileFieldError as exc:
                skip(entry, str(exc))
                continue
            # Stored the way the API's own writes store it (no empty segments,
            # no surrounding slashes), so a file reference's path matches it.
            folder = "/".join(part for part in (entry.folder_path or "").split("/") if part)
            fields: _RowFields = (folder, tags, attributes)
            # A row kept from before a location change is checked like a new
            # one: its object may not be at the new location.
            if (
                existing is not None
                and not location_changed
                and (
                    existing.type == entry.type
                    and existing.filename == entry.filename
                    and existing.content_type == entry.content_type
                    and existing.size_bytes == entry.size_bytes
                    and existing.sha256 == entry.sha256
                    and (existing.folder_path or "") == folder
                    and (existing.tags or {}) == tags
                    and (existing.attributes or {}) == attributes
                    and (entry.md5 is None or existing.md5 == entry.md5)
                    and (entry.sha512 is None or existing.sha512 == entry.sha512)
                    and existing.deleted_at is None
                )
            ):
                pending.pop(entry.object_key, None)
                continue
            pending[entry.object_key] = (entry, fields, existing)
        if not pending:
            return

        # A new row needs its org before its connection can be resolved.
        await db.flush()
        try:
            sizes = await _object_sizes(db, repo, list(pending))
        except Exception as exc:  # noqa: BLE001 - reported, the repository still applies
            logger.warning(
                "Could not check bundle catalog objects in the object store",
                extra={
                    "action": "file_repository_apply_catalog",
                    "file_repository_name": repo.name,
                    "error": type(exc).__name__,
                },
            )
            for entry, _, existing in pending.values():
                reason = (
                    f"the object store could not be checked ({type(exc).__name__}); "
                    "import the bundle again once the store is reachable"
                )
                if location_changed and existing is not None and existing.deleted_at is None:
                    # Unverified at the new location: hide it, so the retry is
                    # a change that checks it again rather than a no-op.
                    existing.deleted_at = now
                    existing.updated_at = now
                    reason += "; the file is hidden until then"
                skip(entry, reason)
            return

        for entry, (folder, tags, attributes), existing in pending.values():
            size = sizes.get(entry.object_key)
            problem = None
            if size is None:
                problem = "the object is not in the bucket; copy it there, then import again"
            elif size != entry.size_bytes:
                problem = (
                    f"the object in the bucket is {size} bytes, the bundle says {entry.size_bytes}"
                )
            if problem is not None:
                if location_changed and existing is not None and existing.deleted_at is None:
                    # The row's object is not at the repository's new location:
                    # hide it (soft delete) rather than keep a claim nothing
                    # backs. A later import that finds the object restores it.
                    existing.deleted_at = now
                    existing.updated_at = now
                    problem += "; the file is hidden until it is"
                skip(entry, problem)
                continue
            if existing is None:
                db.add(
                    StoredFile(
                        id=uuid4(),
                        file_repository_id=repo.id,
                        type=entry.type,
                        filename=entry.filename,
                        content_type=entry.content_type,
                        size_bytes=entry.size_bytes,
                        sha256=entry.sha256,
                        md5=entry.md5,
                        sha512=entry.sha512,
                        object_key=entry.object_key,
                        source="bundle",
                        folder_path=folder,
                        tags=tags,
                        attributes=attributes,
                    )
                )
                continue
            existing.type = entry.type
            existing.filename = entry.filename
            existing.content_type = entry.content_type
            existing.size_bytes = entry.size_bytes
            existing.sha256 = entry.sha256
            if entry.md5 is not None:
                existing.md5 = entry.md5
            if entry.sha512 is not None:
                existing.sha512 = entry.sha512
            existing.folder_path = folder
            existing.tags = tags
            existing.attributes = attributes
            existing.deleted_at = None
            existing.updated_at = now

    @staticmethod
    def _validate_payload_connection(
        name: str, kind: str, endpoint_url: str, config: dict[str, object]
    ) -> dict[str, object]:
        """Enforce the same kind-config and endpoint-mode rules as the REST API.

        Bundle imports bypass the REST schemas and previously wrote
        ``endpoint_url`` verbatim — without this, a bundle could point a
        platform-credential repository at a foreign endpoint (or store
        plaintext credentials) that the API would refuse.

        Returns the NORMALIZED config, which the caller must persist:
        pydantic's coercions (e.g. ``"false"`` -> ``False`` for the SSRF
        opt-in) have to reach the database, or a raw truthy string would
        later pass as an opt-in.
        """
        from fastapi import HTTPException

        from .....routers.repositories import _validate_endpoint_for_mode

        try:
            normalized = normalize_storage_config(kind, config)
            _validate_endpoint_for_mode(endpoint_url, normalized)
        except StorageKindValidationError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"File repository '{name}': {exc}",
            ) from exc
        except HTTPException as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"File repository '{name}': {exc.detail}",
            ) from exc
        return normalized

    @staticmethod
    async def _clear_org_defaults(db: AsyncSession, *, exclude_id: UUID) -> None:
        """Clear the org's other default rows, flushing before the caller's write.

        The partial unique index (one default per org) is checked per
        statement, so the clears must reach the database before the new
        default row is inserted or updated within the same transaction.

        Requires a concrete org context: without one the criterion would
        span every organization and demote other tenants' defaults. All
        import paths bind the bundle's org before applying (see
        ``single_yaml.import_single_yaml``), so an unscoped call is a
        programming error, not a bundle problem.
        """
        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            raise PlatformSyncError(
                "INTERNAL_ERROR",
                detail=("File repository default changes require an active organization context"),
            )
        rows = (
            (
                await db.execute(
                    select(FileRepository).where(
                        FileRepository.org_id == org_id,
                        FileRepository.is_default == True,  # noqa: E712
                        FileRepository.id != exclude_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return
        now = datetime.now(UTC)
        for row in rows:
            row.is_default = False
            row.updated_at = now
        await db.flush()

    @staticmethod
    async def _refuse_shadowing_a_shared_repository(db: AsyncSession, name: str) -> None:
        """Refuse a new repository whose name flows find in the shared organization.

        The same rule as the API's create and rename: a repository of this
        organization called ``name`` would take the shared one's place for
        those flows.
        """
        from fastapi import HTTPException

        from .....routers.repositories import _refuse_shadowing_a_shared_repository

        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            raise PlatformSyncError(
                "INTERNAL_ERROR",
                detail="Creating a file repository requires an active organization context",
            )
        try:
            await _refuse_shadowing_a_shared_repository(db, name, org_id)
        except HTTPException as exc:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=f"File repository '{name}': {exc.detail}",
            ) from exc

    async def apply_upsert(
        self,
        db: AsyncSession,
        natural_key: str,
        payload: dict[str, object],
        *,
        platform_admin: bool = False,
        reference_warnings: list[str] | None = None,
    ) -> None:
        """Create or update the repository named in the payload (falling back to ``natural_key``).

        ``platform_admin``: the import runs with platform-admin rights, so
        the repository may sit anywhere and its catalog entries may name any
        object in its bucket. Otherwise the API's rule applies: a
        platform-credential repository must use the platform bucket, with its
        prefix scoped into the organization's namespace, and its catalog stays
        there too. Catalog entries that are not applied are named in
        ``reference_warnings``.

        On update, keys absent from the payload keep their current column
        values; on create they fall back to defaults (``kind="s3"``,
        ``prefix="files"``). An explicit ``None`` for the endpoint URL, bucket,
        or prefix is stored as the empty string.
        """
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(select(FileRepository).where(FileRepository.name == name))
        ).scalar_one_or_none()

        if existing is None:
            await self._refuse_shadowing_a_shared_repository(db, name)
            kind = _payload_string(payload, "kind", "s3")
            config = self._payload_config(payload, {})
            endpoint_url = _payload_string(payload, "endpoint_url", "", none_value="")
            if not endpoint_url:
                if uses_custom_credentials(config):
                    raise PlatformSyncError(
                        "BUNDLE_INVALID",
                        detail=(
                            f"File repository '{name}': endpoint_url is required "
                            "when per-repository credential refs are set"
                        ),
                    )
                # Platform-mode bundles may omit the endpoint; defaulting to the
                # deployment's endpoint keeps them portable across environments
                # (an empty endpoint would only produce a broken row anyway).
                endpoint_url = get_settings().s3_endpoint_url
            config = self._validate_payload_connection(name, kind, endpoint_url, config)
            row = FileRepository(
                id=uuid4(),
                name=name,
                kind=kind,
                endpoint_url=endpoint_url,
                bucket=_payload_string(payload, "bucket", "", none_value=""),
                prefix=self._normalized_prefix(
                    _payload_string(payload, "prefix", "files", none_value=""), natural_key
                ),
                config=config,
                is_default=bool(payload.get("is_default", False)),
            )
            if not platform_admin:
                row.prefix = await self._scoped_location(
                    db,
                    name,
                    endpoint_url=row.endpoint_url,
                    bucket=row.bucket,
                    prefix=row.prefix,
                    config=row.config,
                )
            if row.is_default:
                await self._clear_org_defaults(db, exclude_id=row.id)
            db.add(row)
            await self._apply_catalog_files(
                db, row, payload, platform_admin=platform_admin, warnings=reference_warnings
            )
            return

        location_before = (existing.endpoint_url, existing.bucket, existing.prefix)
        if existing.managed:
            ignored = [key for key in _MANAGED_LOCKED_KEYS if key in payload]
            if ignored:
                logger.info(
                    "Ignoring managed file repository connection settings from bundle",
                    extra={
                        "action": "file_repository_apply_upsert",
                        "file_repository_name": name,
                        "ignored_keys": ignored,
                    },
                )
        else:
            new_kind = _payload_string(payload, "kind", existing.kind)
            new_config = self._payload_config(payload, existing.config or {})
            new_endpoint = _payload_string(payload, "endpoint_url", "", none_value="")
            if not new_endpoint:
                # An omitted endpoint means "the platform's" for platform-mode
                # rows on update as on create, so a portable bundle repairs a
                # row left behind by a previous store; rows with their own
                # credentials keep the endpoint they have.
                new_endpoint = (
                    existing.endpoint_url
                    if uses_custom_credentials(new_config)
                    else get_settings().s3_endpoint_url
                )
            new_config = self._validate_payload_connection(name, new_kind, new_endpoint, new_config)
            new_bucket = _payload_string(payload, "bucket", existing.bucket, none_value="")
            new_prefix = self._normalized_prefix(
                _payload_string(payload, "prefix", existing.prefix, none_value=""), natural_key
            )
            # As the API does on update: the location is scoped only when it
            # changes (or the row returns to platform credentials), so a row a
            # platform admin placed elsewhere survives a re-import unchanged.
            returns_to_platform_mode = uses_custom_credentials(
                existing.config or {}
            ) and not uses_custom_credentials(new_config)
            if not platform_admin and (
                (new_endpoint, new_bucket, new_prefix) != location_before
                or returns_to_platform_mode
            ):
                new_prefix = await self._scoped_location(
                    db,
                    name,
                    endpoint_url=new_endpoint,
                    bucket=new_bucket,
                    prefix=new_prefix,
                    config=new_config,
                )
            existing.kind = new_kind
            existing.endpoint_url = new_endpoint
            existing.bucket = new_bucket
            existing.prefix = new_prefix
            existing.config = new_config
        if "is_default" in payload and payload["is_default"] is not None:
            wants_default = bool(payload["is_default"])
            if wants_default and not existing.is_default:
                await self._clear_org_defaults(db, exclude_id=existing.id)
            existing.is_default = wants_default
        await self._apply_catalog_files(
            db,
            existing,
            payload,
            platform_admin=platform_admin,
            warnings=reference_warnings,
            location_changed=(existing.endpoint_url, existing.bucket, existing.prefix)
            != location_before,
        )
        existing.updated_at = datetime.now(UTC)
