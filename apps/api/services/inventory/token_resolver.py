# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""API-side token-ref resolution for inventory provider clients."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryProviderConfig
from apps.api.services.git_ops import _resolve_owning_org_scope
from apps.api.services.secret_clients import get_backend_clients
from hegemony_inventory_sdk import ProviderErrorCode
from packages.core import get_settings
from packages.core.templates.resolver import TemplateResolver
from packages.core.tenancy import is_default_org

from .errors import InventoryProviderError, ProviderErrorEnvelope


def _template_error_types() -> tuple[type[BaseException], ...]:
    try:
        from jinja2 import TemplateError
    except ImportError:  # pragma: no cover - jinja2 ships with the API
        return ()
    return (TemplateError,)


def _token_resolution_envelope(
    exc: BaseException, *, provider_id: str, provider_type: str, operation: str
) -> ProviderErrorEnvelope:
    """Classify a failed token-ref resolution by whose problem it is.

    A malformed reference (bad template syntax, an unknown backend tag, a path
    outside the org scope, a secret or key that does not exist) is the
    operator's to fix and is reported as ``schema_validation_failed``. Anything
    the backend itself raised while being read (a connection refused, a sealed
    vault, a timeout) is the backend's, and is reported as ``unavailable`` and
    retryable, so a vault restart shows up as what it is rather than as a broken
    provider config that nobody changed.
    """
    if isinstance(exc, (ValueError, TypeError, KeyError, *_template_error_types())):
        return ProviderErrorEnvelope(
            provider_id=provider_id,
            provider_type=provider_type,
            operation=operation,
            code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            message="Provider token reference resolution failed",
            retryable=False,
            cause_chain=[type(exc).__name__],
        )
    return ProviderErrorEnvelope(
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
        code=ProviderErrorCode.UNAVAILABLE,
        message="Provider token could not be read from the secret backend",
        retryable=True,
        cause_chain=[type(exc).__name__],
    )


@asynccontextmanager
async def resolved_provider_token(
    db: AsyncSession,
    token_ref: str | None,
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
) -> AsyncIterator[str | None]:
    """Resolve a provider token ref for one operation and drop references afterwards."""
    token: str | None = None
    try:
        if token_ref:
            try:
                backends = await get_backend_clients(db, [token_ref])
            except Exception as exc:
                raise InventoryProviderError(
                    ProviderErrorEnvelope(
                        provider_id=provider_id,
                        provider_type=provider_type,
                        operation=operation,
                        code=ProviderErrorCode.UNAVAILABLE,
                        message="Provider token backend initialization failed",
                        retryable=True,
                        cause_chain=[type(exc).__name__],
                    )
                ) from exc
            try:
                owning_slug = shared_slug = owner = None
                if db is not None:
                    owner = await db.scalar(
                        select(InventoryProviderConfig.org_id).where(
                            InventoryProviderConfig.id == provider_id
                        )
                    )
                    owning_slug, shared_slug = await _resolve_owning_org_scope(db, owner)
                # Provider configs live on platform-admin-only /inventory routes,
                # so their token_ref may still use env()/file().
                token = TemplateResolver(
                    backends=backends,
                    secrets_dir=get_settings().secrets_dir,
                    secret_org_scope=owning_slug,
                    secret_shared_org_scope=shared_slug,
                    enforce_org_scope=True,
                    allow_unscoped_secret_paths=is_default_org(owner),
                    allow_env_and_file=True,
                ).resolve_string(token_ref)
            except Exception as exc:
                raise InventoryProviderError(
                    _token_resolution_envelope(
                        exc,
                        provider_id=provider_id,
                        provider_type=provider_type,
                        operation=operation,
                    )
                ) from exc
        yield token
    finally:
        token = None
