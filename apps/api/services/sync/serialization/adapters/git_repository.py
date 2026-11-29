# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for Git repository configurations."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import GitRepository
from .....schemas import _validate_git_repo_url, validate_git_secret_ref
from .....schemas_config_exchange import GitRepositoryBundle
from ....secret_backend_validation import is_secret_ref_template
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_int, _slug

logger = logging.getLogger(__name__)

_SECRET_REF_FIELDS = ("auth_secret_ref", "ssh_key_secret_ref")


def _is_bundle_secret_ref(value: str | None) -> bool:
    """Whether ``value`` is a reference a bundle may carry (:class:`GitRepositoryBundle`)."""
    return bool(value) and is_secret_ref_template(str(value).strip())


def _exported_secret_ref(row: GitRepository, field: str) -> str | None:
    """Return the stored ref for ``field``, or ``None`` when a bundle may not carry it.

    A value saved before these fields accepted ``{{ secret('…') }}`` only (a
    plaintext token, or another template such as ``{{ vars.TOKEN }}``) keeps
    working at run time but is left out of the bundle, which accepts the
    bundle grammar alone: one such row must not fail the whole export.
    """
    value = getattr(row, field)
    if not value or _is_bundle_secret_ref(value):
        return value
    logger.warning(
        "Git repository '%s' exported without %s: the stored value is not a secret reference",
        row.name,
        field,
    )
    return None


def _validate_bundle_secret_refs(name: str, payload: dict[str, object]) -> None:
    """Refuse a bundle credential field that is not a ``{{ secret('…') }}`` reference."""
    for field in _SECRET_REF_FIELDS:
        value = payload.get(field)
        if value is None:
            continue
        try:
            validate_git_secret_ref(str(value), field)
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Git repository '{name}': {exc}",
            ) from exc


def _validate_bundle_git_url(name: str, url: str, *, allow_insecure: bool) -> None:
    """Enforce the URL shape/opt-in invariant on imported bundles.

    The REST schemas run ``_validate_git_repo_url`` in their validators, but
    bundle imports bypass those schemas — without this, an imported repo could
    carry an ``http://`` URL with no opt-in (the full DNS SSRF check still runs
    at clone time; this is the cheap import-time shape guard).
    """
    try:
        _validate_git_repo_url(url, allow_insecure=allow_insecure)
    except ValueError as exc:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Git repository '{name}' has an invalid url: {exc}",
        ) from exc


class GitRepositoryAdapter(PlatformSyncAdapter):
    """Exports and applies Git repositories.

    Repository URLs from a bundle are re-validated on import: a bundle is an
    untrusted document, and an unchecked URL is a request the platform would make on
    the author's behalf.
    """

    family = PlatformSyncResourceFamily.GIT_REPOSITORY

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`GitRepositoryBundle`."""
        return GitRepositoryBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted Git repository as a ``git_repositories/<slug>.yaml`` item."""
        rows = (
            (
                await db.execute(
                    select(GitRepository)
                    .where(GitRepository.deleted_at.is_(None))
                    .order_by(GitRepository.name.asc())
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"git_repositories/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "url": row.url,
                    "branch": row.branch,
                    "auth_secret_ref": _exported_secret_ref(row, "auth_secret_ref"),
                    "ssh_key_secret_ref": _exported_secret_ref(row, "ssh_key_secret_ref"),
                    "sync_stale_seconds": row.sync_stale_seconds,
                    "allow_insecure_url": bool(row.allow_insecure_url),
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live repository payloads keyed by name, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the Git repository named ``natural_key``.

        The URL is re-validated against the effective ``allow_insecure_url`` opt-in
        on create and whenever the payload changes the URL or touches the flag.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` when a created repository lacks a
                URL, an update empties it, the URL fails validation, or a
                credential field is not a secret reference.
        """
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.name == name, GitRepository.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        allow_insecure = bool(payload.get("allow_insecure_url", False))
        _validate_bundle_secret_refs(name, payload)
        if existing is None:
            url = str(payload.get("url") or "").strip()
            if not url:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail="Git repository payload must include a non-empty 'url'",
                )
            _validate_bundle_git_url(name, url, allow_insecure=allow_insecure)
            db.add(
                GitRepository(
                    id=uuid4(),
                    name=name,
                    url=url,
                    branch=str(payload.get("branch") or "main"),
                    auth_secret_ref=str(payload.get("auth_secret_ref"))
                    if payload.get("auth_secret_ref") is not None
                    else None,
                    ssh_key_secret_ref=str(payload.get("ssh_key_secret_ref"))
                    if payload.get("ssh_key_secret_ref") is not None
                    else None,
                    sync_stale_seconds=_coerce_int(payload.get("sync_stale_seconds"), 300),
                    allow_insecure_url=bool(payload.get("allow_insecure_url", False)),
                )
            )
            return

        # Validate against the effective opt-in: a URL change OR the flag flipping
        # off must re-check the (possibly unchanged) URL.
        effective_url = str(payload.get("url") or "").strip() if "url" in payload else existing.url
        if "url" in payload and not effective_url:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Git repository '{name}' has an empty url",
            )
        if payload.get("allow_insecure_url") is not None or "url" in payload:
            _validate_bundle_git_url(name, effective_url, allow_insecure=allow_insecure)
        if "url" in payload:
            existing.url = effective_url
        existing.branch = str(payload.get("branch") or existing.branch)
        # A field exported as None (see _exported_secret_ref) keeps its stored
        # value, so a round trip does not drop a working credential, unless
        # the bundle sets the other mode: one replaces the other, and keeping
        # both would leave the repository with two auth modes.
        supplied = {field: payload.get(field) for field in _SECRET_REF_FIELDS}
        for field in _SECRET_REF_FIELDS:
            value = supplied[field]
            other_supplied = any(
                supplied[other] is not None for other in _SECRET_REF_FIELDS if other != field
            )
            stored = getattr(existing, field)
            if value is not None:
                setattr(existing, field, str(value))
            elif stored and not _is_bundle_secret_ref(stored) and not other_supplied:
                continue
            else:
                setattr(existing, field, None)
        if payload.get("sync_stale_seconds") is not None:
            existing.sync_stale_seconds = _coerce_int(
                payload.get("sync_stale_seconds"), existing.sync_stale_seconds or 300
            )
        if payload.get("allow_insecure_url") is not None:
            existing.allow_insecure_url = bool(payload.get("allow_insecure_url"))
        existing.updated_at = datetime.now(UTC)
