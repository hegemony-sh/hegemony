# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for secret metadata.

Secret *values* never travel in a bundle. What is exported is where a secret lives -
its backend and folder - so an imported instance knows what to resolve, and an
operator supplies the values out of band.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Set
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily
from packages.core.tenancy import is_default_org

from .....models import Organization, Secret, SecretBackend
from .....tenancy import Unscoped, current_org_id
from .... import secret_clients
from ....secret_backend_validation import (
    SecretBackendValidationError,
    is_foreign_org_secret_namespace,
    is_unscoped_secret_folder,
    validate_folder_security,
)
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_datetime, _coerce_optional_str, _coerce_sorted_unique_string_list, _slug

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SecretBackendSyncAction:
    """Backend key/value write staged until the DB import transaction commits."""

    secret_name: str
    backend_id: UUID
    backend_tag: str
    folder: str
    requested_keys: list[str]
    values: dict[str, object] | None

    @property
    def has_secret_values(self) -> bool:
        """Whether this action carries actual secret values, not just requested key names."""
        return bool(self.values)


@dataclass(frozen=True, slots=True)
class SecretBackendSyncResult:
    """Outcome of a staged secret backend sync."""

    action: SecretBackendSyncAction
    wrote: bool


class SecretPayload(BaseModel):
    """Payload for one secret's location, never its value.

    ``claimed`` marks a secret that registers data already present in the backend,
    and must survive a round trip so a later delete stays metadata-only instead of
    destroying data the platform did not create.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    backend_ref: str | None = None
    backend_scheme: str | None = None
    backend_name: str | None = None
    folder: str | None = None
    # Claimed secrets register pre-existing backend data; the flag must survive
    # export/import so a later delete stays metadata-only.
    claimed: bool = False
    keys: list[str] | None = None
    values: dict[str, str] | None = None
    last_rotated_at: datetime | None = None

    @field_validator("values")
    @classmethod
    def validate_values(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Validate secret values consistently with the public Secrets API."""
        if value is None:
            return value

        import re

        key_pattern = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")
        for key, secret_value in value.items():
            if not key_pattern.match(key):
                raise ValueError(
                    f"Key '{key}' is invalid. Keys must start with a letter and contain only letters, numbers, and underscores."
                )
            if not secret_value:
                raise ValueError(f"Value for key '{key}' cannot be empty.")
        return value


class SecretAdapter(PlatformSyncAdapter):
    """Exports and applies secret metadata, resolving backend references by name."""

    family = PlatformSyncResourceFamily.SECRET

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`SecretPayload`, the payload contract for both import and export."""
        return SecretPayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return :class:`SecretBundle`, the single-YAML export contract (no values)."""
        from .....schemas_config_exchange import SecretBundle

        return SecretBundle

    @staticmethod
    async def resolve_backend(
        db: AsyncSession, name: str, payload: dict[str, object]
    ) -> tuple[SecretBackend | None, str | None, bool]:
        """Find the backend the payload names, by tag, then scheme, then name.

        Returns the backend (None when the payload names none), which field
        matched, and whether the payload named a backend at all.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the payload
                names a backend that does not exist here.
        """

        def _text(field: str) -> str | None:
            value = payload.get(field)
            return value if isinstance(value, str) and value else None

        backend_ref = _text("backend_ref")
        backend_scheme = _text("backend_scheme")
        backend_name = _text("backend_name")
        selector_provided = bool(backend_ref or backend_scheme or backend_name)

        for source, column, value in (
            ("backend_ref", SecretBackend.tag, backend_ref),
            ("backend_scheme", SecretBackend.scheme, backend_scheme),
            ("backend_name", SecretBackend.name, backend_name),
        ):
            if not value:
                continue
            backend = (
                await db.execute(select(SecretBackend).where(column == value))
            ).scalar_one_or_none()
            if backend is not None:
                return backend, source, True

        if selector_provided:
            named = ", ".join(
                f"{field}={value!r}"
                for field, value in (
                    ("backend_ref", backend_ref),
                    ("backend_scheme", backend_scheme),
                    ("backend_name", backend_name),
                )
                if value
            )
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Secret '{name}' names a secret backend that does not exist here "
                    f"({named}). Add that backend, or change the secret's backend_ref to "
                    "the tag of an existing backend (Settings > Secret backends)."
                ),
            )
        return None, None, False

    async def resolve_import_backend(
        self, db: AsyncSession, name: str, payload: dict[str, object]
    ) -> tuple[SecretBackend | None, str | None, bool, Secret | None]:
        """Resolve the payload's backend and hold it to the existing secret's.

        The backend is part of what a secret is, not something an import moves:
        a secret of this name that already lives in another backend is refused,
        because names are unique per organization and the import cannot create
        a second one. Returns :meth:`resolve_backend`'s result plus the existing
        secret, if any.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the backend is
                unknown, or a secret of this name lives in another backend.
        """
        backend, match_source, selector_provided = await self.resolve_backend(db, name, payload)
        existing = await self._existing_secret(db, name)
        if backend is not None:
            await self._refuse_other_backend(db, name, existing, backend.id, backend.tag)
        return backend, match_source, selector_provided, existing

    async def check_import_backend(
        self,
        db: AsyncSession,
        name: str,
        payload: dict[str, object],
        planned_backends: dict[str, set[str]] | None = None,
    ) -> None:
        """Raise what :meth:`resolve_import_backend` would raise at import.

        ``planned_backends`` maps ``backend_ref``/``backend_scheme``/``backend_name``
        to the tags, schemes and names of the backends the same bundle defines.
        A preview applies nothing, so a backend the bundle is about to create
        is not in the database yet; naming one is not an error there, as long
        as no secret of this name already lives in another backend.

        Raises:
            PlatformSyncError: as :meth:`resolve_import_backend`.
        """
        try:
            await self.resolve_import_backend(db, name, payload)
        except PlatformSyncError:
            planned = next(
                (
                    value
                    for field in ("backend_ref", "backend_scheme", "backend_name")
                    if isinstance(value := payload.get(field), str)
                    and value in (planned_backends or {}).get(field, set())
                ),
                None,
            )
            if planned is None:
                raise
            # Not created yet, so any backend the secret already lives in is another one.
            existing = await self._existing_secret(db, name)
            await self._refuse_other_backend(db, name, existing, None, planned)

    @staticmethod
    async def _existing_secret(db: AsyncSession, name: str) -> Secret | None:
        return (await db.execute(select(Secret).where(Secret.name == name))).scalar_one_or_none()

    @staticmethod
    async def _refuse_other_backend(
        db: AsyncSession,
        name: str,
        existing: Secret | None,
        backend_id: UUID | None,
        backend_label: str,
    ) -> None:
        """Refuse a secret named in another backend than the one it lives in."""
        if existing is None or existing.backend_id is None or existing.backend_id == backend_id:
            return
        current = await db.get(SecretBackend, existing.backend_id)
        current_tag = current.tag if current is not None else str(existing.backend_id)
        raise PlatformSyncError(
            "OPERATOR_ACTION_REQUIRED",
            detail=(
                f"Secret '{name}' already exists in backend '{current_tag}', so it cannot "
                f"be created in backend '{backend_label}': secret names are unique. Rename "
                "the secret in the bundle to create it there, or set its backend_ref to "
                f"'{current_tag}' to update the existing one."
            ),
        )

    @staticmethod
    async def _get_default_backend(db: AsyncSession) -> SecretBackend | None:
        result = await db.execute(
            select(SecretBackend)
            .where(
                SecretBackend.is_default == True,  # noqa: E712
                SecretBackend.enabled.is_(True),
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def _sync_backend_values(
        *,
        db: AsyncSession,
        backend: SecretBackend | None,
        folder: str,
        requested_keys: list[str],
        values: dict[str, object] | None,
    ) -> bool:
        if not requested_keys:
            requested_keys = []
        if not requested_keys and not values:
            return False
        if backend is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    "Secret import requires a resolvable backend when 'keys' or 'values' are provided "
                    f"(folder='{folder}')"
                ),
            )

        # The deps-aware builder: a backend config may embed {{ secret('scheme://...') }}
        # refs to a tier-0 backend, which the plain get_backend_client can't resolve.
        backend_client = await secret_clients.get_backend_client_for(db, backend)
        if backend_client is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Secret backend '{backend.tag}' could not be initialized while importing "
                    f"requested keys for folder '{folder}'"
                ),
            )

        try:
            existing_values = await asyncio.to_thread(backend_client.read, folder)
        except Exception as exc:  # pragma: no cover - backend specific failures
            raise PlatformSyncError(
                "SECRET_BACKEND_UNAVAILABLE",
                detail=(
                    f"Failed to read existing values from backend '{backend.tag}' for "
                    f"folder '{folder}': {exc}"
                ),
            ) from exc

        values_to_write: dict[str, object]
        if existing_values is None:
            values_to_write = {}
        elif isinstance(existing_values, dict):
            values_to_write = dict(existing_values)
        else:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Backend '{backend.tag}' returned non-object data for folder '{folder}'; "
                    "operator must reconcile backend state before import"
                ),
            )

        for key in requested_keys:
            values_to_write.setdefault(key, "")
        if values:
            values_to_write.update(values)

        if existing_values is not None and values_to_write == existing_values:
            return False

        # The admin-set read_only flag applies to sync imports too; checked only when
        # an actual write is needed so no-op imports still pass against frozen backends.
        if backend.read_only:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Secret backend '{backend.tag}' is marked read-only; cannot write "
                    f"imported values for folder '{folder}'"
                ),
            )

        try:
            await asyncio.to_thread(backend_client.write, folder, values_to_write)
        except Exception as exc:  # pragma: no cover - backend specific failures
            raise PlatformSyncError(
                "SECRET_BACKEND_UNAVAILABLE",
                detail=(
                    f"Failed to initialize backend keys for secret folder '{folder}' on "
                    f"backend '{backend.tag}': {exc}"
                ),
            ) from exc
        return True

    @staticmethod
    def _stage_backend_sync_action(
        *,
        secret_name: str,
        backend: SecretBackend | None,
        folder: str,
        requested_keys: list[str],
        values: dict[str, object] | None,
    ) -> list[SecretBackendSyncAction]:
        if not requested_keys and not values:
            return []
        if backend is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    "Secret import requires a resolvable backend when 'keys' or 'values' "
                    f"are provided (secret='{secret_name}', folder='{folder}')"
                ),
            )
        return [
            SecretBackendSyncAction(
                secret_name=secret_name,
                backend_id=backend.id,
                backend_tag=backend.tag,
                folder=folder,
                requested_keys=list(requested_keys),
                values=dict(values) if values else None,
            )
        ]

    @staticmethod
    async def _read_backend_key_names(
        db: AsyncSession, backend: SecretBackend | None, folder: str
    ) -> list[str]:
        if backend is None or not backend.enabled:
            return []

        # The deps-aware builder: a backend config may embed {{ secret('scheme://...') }}
        # refs to a tier-0 backend, which the plain get_backend_client can't resolve.
        backend_client = await secret_clients.get_backend_client_for(db, backend)
        if backend_client is None:
            return []

        try:
            backend_data = await asyncio.to_thread(backend_client.read, folder)
        except Exception as exc:  # pragma: no cover - backend specific failures
            logger.warning(
                "platform_sync_secret_key_metadata_read_failed",
                extra={"backend_id": str(backend.id), "folder": folder, "error": str(exc)},
            )
            return []

        if not isinstance(backend_data, dict):
            return []
        return _coerce_sorted_unique_string_list(list(backend_data.keys()))

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export each secret's location metadata plus its live key names — never values.

        Key names are read from the resolved backend so an importing instance
        knows which keys to expect; a backend that is missing, disabled, or
        unreadable degrades to an empty key list rather than failing export.
        """
        return await self._export_rows(db, select(Secret))

    async def export_named_items(
        self, db: AsyncSession, names: Set[str]
    ) -> list[AdapterExportItem]:
        """Export the secrets called ``names``; the other ones are not read from their backend."""
        return await self._export_rows(db, select(Secret).where(Secret.name.in_(names)))

    async def _export_rows(
        self, db: AsyncSession, query: Select[tuple[Secret]]
    ) -> list[AdapterExportItem]:
        rows = (await db.execute(query.order_by(Secret.name.asc()))).scalars().all()
        backend_ids = sorted({row.backend_id for row in rows if row.backend_id is not None})
        backends = (
            (await db.execute(select(SecretBackend).where(SecretBackend.id.in_(backend_ids))))
            .scalars()
            .all()
            if backend_ids
            else []
        )
        backend_by_id = {backend.id: backend for backend in backends}

        exports: list[AdapterExportItem] = []
        for row in rows:
            backend = backend_by_id.get(row.backend_id)
            keys = await self._read_backend_key_names(db, backend, row.folder)
            exports.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=row.name,
                    relative_path=f"secrets/{_slug(row.name)}.yaml",
                    payload={
                        "name": row.name,
                        "description": row.description,
                        "backend_ref": backend.tag if backend else None,
                        "backend_scheme": backend.scheme if backend else None,
                        "backend_name": backend.name if backend else None,
                        "folder": row.folder,
                        "claimed": row.claimed,
                        "keys": keys,
                        "last_rotated_at": row.last_rotated_at.isoformat()
                        if isinstance(row.last_rotated_at, datetime)
                        else None,
                    },
                )
            )
        return exports

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the :meth:`export_items` payloads keyed by secret name, for diffing."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> list[SecretBackendSyncAction] | None:
        """Create or update the secret row for ``natural_key`` and stage backend writes.

        The backend is resolved by ``backend_ref`` tag first, then
        ``backend_scheme``, then ``backend_name``, falling back to the existing
        row's backend or — when keys/values require one — the default enabled
        backend. The folder defaults into the importing org's namespace and is
        rejected when it points at another org's or fails the traversal checks.
        Key/value writes are only staged here; they run after the DB
        transaction commits, via :func:`run_secret_backend_syncs`.

        Returns:
            The staged backend sync actions — empty when the payload carries
            no ``keys`` or ``values``.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` for a name mismatch with the
                manifest or an unsafe/foreign-org folder;
                ``OPERATOR_ACTION_REQUIRED`` when no backend can be resolved.
        """
        payload_name = payload.get("name")
        if payload_name is not None and str(payload_name).strip() != natural_key:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Secret payload name {payload_name!r} does not match manifest "
                    f"natural_key {natural_key!r}"
                ),
            )
        name = natural_key
        raw_values = payload.get("values")
        provided_values: dict[str, object] | None = (
            {str(key): value for key, value in raw_values.items()}
            if isinstance(raw_values, dict)
            else None
        )
        value_keys = list(provided_values.keys()) if provided_values else []
        requested_keys = _coerce_sorted_unique_string_list(
            [*_coerce_sorted_unique_string_list(payload.get("keys")), *value_keys]
        )

        (
            backend,
            backend_match_source,
            backend_selector_provided,
            existing,
        ) = await self.resolve_import_backend(db, name, payload)

        if existing is not None and backend is None and not backend_selector_provided:
            backend = (
                await db.get(SecretBackend, existing.backend_id) if existing.backend_id else None
            )

        if backend is None and not backend_selector_provided and requested_keys:
            backend = await self._get_default_backend(db)
            if backend is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=(
                        f"Secret '{name}' import requires a default enabled backend when "
                        "'keys' or 'values' are provided without an explicit backend selector"
                    ),
                )

        if backend is not None and backend_match_source in {"backend_scheme", "backend_name"}:
            logger.info(
                "platform_sync_secret_backend_fallback_resolved",
                extra={
                    "secret_name": name,
                    "match_source": backend_match_source,
                    "backend_id": str(backend.id),
                },
            )

        # Imports run bound to the bundle's target org; resolve its slug so both
        # the default folder and the confinement guard below use the right org.
        active_org = current_org_id.get()
        org_slug = (
            None
            if isinstance(active_org, Unscoped)
            else await db.scalar(select(Organization.slug).where(Organization.id == active_org))
        )
        org_is_default = not isinstance(active_org, Unscoped) and is_default_org(active_org)
        folder_value = payload.get("folder")
        if isinstance(folder_value, str) and folder_value:
            folder = folder_value
            # A bundle must not write a secret value into another org's store
            # namespace. Backends are shared across tenants, so a folder under
            # orgs/<other>/ would land the value in that org's namespace while
            # this import is bound to a different org (and could clobber the
            # other org's data). A folder outside orgs/ belongs to the default
            # organization. Mirror the interactive create/claim guard. Only
            # enforce when the target org is known: the imported Secret row is
            # org-stamped from the same active org (before_flush net), so a real
            # import is always bound; an unbound/platform-level call has no
            # single target org to confine to, and the runtime secret() resolver
            # still denies cross-org resolution at read time.
            if org_slug is not None and is_foreign_org_secret_namespace(
                folder, org_slug, org_is_default=org_is_default
            ):
                owner = (
                    "the default organization"
                    if is_unscoped_secret_folder(folder)
                    else "another organization"
                )
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"Secret '{name}': folder '{folder}' belongs to {owner}",
                )
        else:
            # Default into the importing org's secret namespace, not always the
            # default org's.
            folder = f"orgs/{org_slug or 'default'}/secrets/{_slug(name)}"
        # Imported folders may be backend-native (spaces etc.), but traversal/absolute/
        # control sequences must never reach a (possibly filesystem-backed) plugin.
        try:
            validate_folder_security(folder)
        except SecretBackendValidationError as exc:
            raise PlatformSyncError("BUNDLE_INVALID", detail=f"Secret '{name}': {exc}") from exc

        sync_actions = self._stage_backend_sync_action(
            secret_name=name,
            backend=backend,
            folder=folder,
            requested_keys=requested_keys,
            values=provided_values,
        )

        if existing is None:
            db.add(
                Secret(
                    id=uuid4(),
                    name=name,
                    description=_coerce_optional_str(payload.get("description")),
                    backend_id=backend.id if backend else None,
                    folder=folder,
                    claimed=bool(payload.get("claimed", False)),
                    last_rotated_at=_coerce_datetime(payload.get("last_rotated_at")),
                )
            )
            return sync_actions

        existing.description = _coerce_optional_str(payload.get("description"))
        # resolve_import_backend refused any other backend, so this only fills
        # in a backend for a secret that had none.
        if existing.backend_id is None and backend is not None:
            existing.backend_id = backend.id
        existing.folder = folder
        existing.claimed = bool(payload.get("claimed", existing.claimed))
        # A metadata-only import (an export carries no values and no rotation
        # time) keeps the rotation time; only an explicit one replaces it.
        if not provided_values and payload.get("last_rotated_at") is not None:
            existing.last_rotated_at = _coerce_datetime(payload.get("last_rotated_at"))
        existing.updated_at = datetime.now(UTC)
        return sync_actions


async def run_secret_backend_syncs(
    db: AsyncSession,
    actions: list[SecretBackendSyncAction],
) -> list[SecretBackendSyncResult]:
    """Run staged secret backend syncs after the metadata transaction commits.

    Backend writes are intentionally outside the import transaction so a failed
    DB commit cannot leave external secret state ahead of application metadata.
    ``last_rotated_at`` is advanced only when a provided secret value actually
    changes backend state.
    """
    results: list[SecretBackendSyncResult] = []
    if not actions:
        return results

    for action in actions:
        backend = await db.get(SecretBackend, action.backend_id)
        if backend is None or not backend.enabled:
            raise PlatformSyncError(
                "SECRET_BACKEND_UNAVAILABLE",
                detail=(
                    f"Secret backend '{action.backend_tag}' is no longer available while "
                    f"syncing secret '{action.secret_name}'"
                ),
                metadata={
                    "secret": action.secret_name,
                    "backend_id": str(action.backend_id),
                    "folder": action.folder,
                },
            )

        wrote = await SecretAdapter._sync_backend_values(
            db=db,
            backend=backend,
            folder=action.folder,
            requested_keys=action.requested_keys,
            values=action.values,
        )
        if wrote and action.has_secret_values:
            secret = (
                await db.execute(select(Secret).where(Secret.name == action.secret_name))
            ).scalar_one_or_none()
            if secret is not None:
                now = datetime.now(UTC)
                secret.last_rotated_at = now
                secret.updated_at = now
        results.append(SecretBackendSyncResult(action=action, wrote=wrote))

    return results
