# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Token-ref resolution failures are classified by whose problem they are.

A reference the operator wrote wrong is a config error; a backend that could
not be read is an outage. The two used to be reported identically, so a sealed
vault showed up on the provider page as a broken provider config.
"""

from __future__ import annotations

from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.services.inventory import token_resolver
from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.inventory.token_resolver import resolved_provider_token
from apps.api.tenancy import DEFAULT_ORG_ID
from hegemony_inventory_sdk import ProviderErrorCode


class _Backend:
    def __init__(self, *, raises: BaseException | None = None, value: dict | None = None) -> None:
        self.raises = raises
        self.value = value

        self.reads: list[str] = []

    def read(self, path: str) -> dict | None:
        self.reads.append(path)
        if self.raises is not None:
            raise self.raises
        return self.value


class _Db:
    """Answers the one query the resolver makes: which organization owns the provider."""

    def __init__(self, owner: UUID) -> None:
        self.owner = owner

    async def scalar(self, _statement: object) -> UUID:
        return self.owner


def _install(monkeypatch: pytest.MonkeyPatch, backend: _Backend) -> None:
    async def fake_build(_db: object, _refs: object) -> dict[str, _Backend]:
        return {"vault": backend}

    async def fake_scope(_db: object, org_id: object) -> tuple[str | None, str | None]:
        return ("default" if org_id == DEFAULT_ORG_ID else "acme"), None

    monkeypatch.setattr(token_resolver, "get_backend_clients", fake_build)
    monkeypatch.setattr(token_resolver, "_resolve_owning_org_scope", fake_scope)


async def _resolve(token_ref: str, *, owner: UUID = DEFAULT_ORG_ID) -> str | None:
    """Resolve a provider's token ref; the provider belongs to ``owner``."""
    async with resolved_provider_token(
        cast(AsyncSession, _Db(owner)),
        token_ref,
        provider_id="netbox:primary",
        provider_type="netbox",
        operation="test_connection",
    ) as token:
        return token


@pytest.mark.asyncio
async def test_a_backend_that_cannot_be_read_is_unavailable_and_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Backend(raises=ConnectionError("vault sealed")))

    with pytest.raises(InventoryProviderError) as raised:
        await _resolve("{{ secret('vault://netbox/token') }}")

    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.UNAVAILABLE
    assert envelope.retryable is True
    assert envelope.message == "Provider token could not be read from the secret backend"
    assert envelope.cause_chain == ["ConnectionError"]


@pytest.mark.asyncio
async def test_a_reference_that_does_not_resolve_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing secret is the operator's to fix, not the backend's."""
    _install(monkeypatch, _Backend(value=None))

    with pytest.raises(InventoryProviderError) as raised:
        await _resolve("{{ secret('vault://netbox/token') }}")

    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert envelope.retryable is False
    assert envelope.message == "Provider token reference resolution failed"


@pytest.mark.asyncio
async def test_a_malformed_template_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Backend(value={"token": "t"}))

    with pytest.raises(InventoryProviderError) as raised:
        await _resolve("{{ secret('vault://netbox/token' }}")

    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


@pytest.mark.asyncio
async def test_a_readable_secret_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Backend(value={"token": "s3cret"}))

    assert await _resolve("{{ secret('vault://netbox/token') }}") == "s3cret"


@pytest.mark.asyncio
async def test_a_path_outside_orgs_is_a_config_error_for_another_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paths outside ``orgs/`` belong to the default organization.

    Another organization's provider is refused one before the backend is read.
    """
    backend = _Backend(value={"token": "s3cret"})
    _install(monkeypatch, backend)

    with pytest.raises(InventoryProviderError) as raised:
        await _resolve("{{ secret('vault://netbox/token') }}", owner=uuid4())

    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert backend.reads == []


@pytest.mark.asyncio
async def test_another_organization_resolves_its_own_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Backend(value={"token": "s3cret"}))

    ref = "{{ secret('vault://orgs/acme/secrets/netbox/token') }}"
    assert await _resolve(ref, owner=uuid4()) == "s3cret"


@pytest.mark.asyncio
async def test_an_env_token_ref_still_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider configs are platform-admin configuration, so env() stays allowed."""
    _install(monkeypatch, _Backend(value=None))
    monkeypatch.setenv("HEGEMONY_TEST_NETBOX_TOKEN", "from-env")

    assert await _resolve("{{ env('HEGEMONY_TEST_NETBOX_TOKEN') }}") == "from-env"
