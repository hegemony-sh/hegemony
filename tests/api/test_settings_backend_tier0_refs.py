# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for tier-0 ``{{ secret('scheme://...') }}`` refs in secret-backend configs.

A backend config may reference secrets from "tier-0" backends — backends whose own
config resolves with env()/file() alone (e.g. the internal Vault). This keeps the
bootstrap chicken-and-egg impossible by construction: refs may only point at targets
that depend on nothing else. Fixture style mirrors
``tests/api/test_settings_secret_backend_update.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base, SecretBackend
from apps.api.routers import secrets as secrets_router
from apps.api.routers.settings import (
    INTERNAL_VAULT_TAG,
    _validate_placeholder_refs,
    create_secrets_backend,
    # Alias: pytest would collect the endpoint, whose name starts with test_.
    test_secrets_backend as run_connectivity_test,
    update_secrets_backend,
)
from apps.api.schemas import SecretBackendCreate, SecretBackendUpdate
from apps.api.services import secret_clients
from apps.api.services.connection_checks import check_secret_backends
from packages.core.secret_backends import registry as reg
from packages.core.templates import find_secret_ref_schemes
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def mock_principal() -> Principal:
    """Create a mock principal for testing."""
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def _tier0_backend(scheme: str = "boot", *, tag: str | None = None) -> SecretBackend:
    """A bootstrap backend row whose config is env/file-only."""
    return SecretBackend(
        id=uuid4(),
        tag=tag or f"tag_{uuid4().hex[:8]}",
        scheme=scheme,
        name="Bootstrap Backend",
        type="vault",
        is_default=False,
        enabled=True,
        config={"address": "http://vault:8200", "token": "{{ env('VAULT_TOKEN') }}"},
    )


def _create_request(scheme: str, config: dict[str, Any]) -> SecretBackendCreate:
    return SecretBackendCreate(
        tag=f"t{uuid4().hex[:10]}",
        scheme=scheme,
        name="Tier1 Backend",
        type="vault",
        is_default=False,
        config=config,
    )


# --- find_secret_ref_schemes -------------------------------------------------------


def test_find_secret_ref_schemes_recurses_nested_values():
    config = {
        "token": "{{ secret('boot://path/key') }}",
        "nested": {"list": ["{{ secret('other://a/b') }}", "plain"]},
        "plain": "{{ env('VAR') }}",
        "number": 5,
    }
    assert find_secret_ref_schemes(config) == {"boot", "other"}
    assert find_secret_ref_schemes({"a": "{{ env('X') }}"}) == set()


# --- placeholder syntax ------------------------------------------------------------


def test_sensitive_field_accepts_secret_ref_by_default():
    _validate_placeholder_refs({"token": "{{ secret('boot://path/key') }}"})  # must not raise


def test_tier0_validation_rejects_secret_ref_when_disallowed():
    with pytest.raises(HTTPException) as exc_info:
        _validate_placeholder_refs(
            {"token": "{{ secret('boot://path/key') }}"}, allow_secret_refs=False
        )
    assert exc_info.value.status_code == 400


# --- create-time tier checks -------------------------------------------------------


@pytest.mark.asyncio
async def test_create_backend_referencing_tier0_backend_succeeds(
    db_session: AsyncSession, mock_principal: Principal
):
    db_session.add(_tier0_backend("boot"))
    await db_session.commit()

    created = await create_secrets_backend(
        request=_create_request("op", {"token": "{{ secret('boot://op/token') }}"}),
        principal=mock_principal,
        db=db_session,
    )
    assert created.config["token"] == "{{ secret('boot://op/token') }}"


@pytest.mark.asyncio
async def test_create_backend_referencing_unknown_scheme_fails(
    db_session: AsyncSession, mock_principal: Principal
):
    with pytest.raises(HTTPException) as exc_info:
        await create_secrets_backend(
            request=_create_request("op", {"token": "{{ secret('nope://op/token') }}"}),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "unknown" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_create_backend_referencing_own_scheme_fails(
    db_session: AsyncSession, mock_principal: Principal
):
    with pytest.raises(HTTPException) as exc_info:
        await create_secrets_backend(
            request=_create_request("op", {"token": "{{ secret('op://op/token') }}"}),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "own scheme" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_backend_referencing_non_tier0_backend_fails(
    db_session: AsyncSession, mock_principal: Principal
):
    """The target of a ref must itself be env/file-only (tier 0) — no chains."""
    db_session.add(_tier0_backend("boot"))
    tier1 = _tier0_backend("middle")
    tier1.config = {"address": "http://x", "token": "{{ secret('boot://a/b') }}"}
    db_session.add(tier1)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_secrets_backend(
            request=_create_request("op", {"token": "{{ secret('middle://op/token') }}"}),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "bootstrap" in exc_info.value.detail


# --- update-time tier checks -------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_backend_update_rejects_secret_refs(
    db_session: AsyncSession, mock_principal: Principal
):
    db_session.add(_tier0_backend("boot"))
    internal = _tier0_backend("vault", tag=INTERNAL_VAULT_TAG)
    db_session.add(internal)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await update_secrets_backend(
            backend_id=internal.id,
            request=SecretBackendUpdate(
                scheme="vault", config={"token": "{{ secret('boot://a/b') }}"}
            ),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_update_rejects_demoting_a_referenced_tier0_backend(
    db_session: AsyncSession, mock_principal: Principal
):
    """A backend other configs reference must keep an env/file-only config."""
    boot = _tier0_backend("boot")
    other = _tier0_backend("second")
    dependent = _tier0_backend("op")
    dependent.config = {"address": "http://x", "token": "{{ secret('boot://op/token') }}"}
    db_session.add_all([boot, other, dependent])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await update_secrets_backend(
            backend_id=boot.id,
            request=SecretBackendUpdate(
                scheme="boot", config={"token": "{{ secret('second://a/b') }}"}
            ),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert dependent.tag in exc_info.value.detail


# --- rotation invalidates dependent clients -----------------------------------------


@pytest.mark.asyncio
async def test_rotating_referenced_secret_clears_backend_client_cache(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Rotating a secret embedded in another backend's config must drop cached clients,
    or the dependent backend keeps using the old credential until an API restart."""
    from apps.api.models import Secret
    from apps.api.schemas import SecretUpdate

    boot = _tier0_backend("boot")
    dependent = _tier0_backend("op")
    dependent.config = {"address": "http://x", "token": "{{ secret('boot://op/token') }}"}
    db_session.add_all([boot, dependent])
    # The config ref boot://op/token addresses folder "op", key "token".
    secret = Secret(id=uuid4(), org_id=None, name="op-token", backend_id=boot.id, folder="op")
    db_session.add(secret)
    await db_session.commit()

    class _WritableClient:
        def read(self, folder: str):
            return {"token": "old"}

        def write(self, folder: str, values: dict) -> None:
            return None

    async def _fake_client(_db, _backend):
        return _WritableClient()

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _fake_client)
    cleared: list[Any] = []
    monkeypatch.setattr(
        secret_clients, "clear_backend_client_cache", lambda *a, **k: cleared.append(a)
    )

    await secrets_router.update_secret(
        secret_id=secret.id,
        request=SecretUpdate(values={"token": "rotated"}),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert cleared, "Expected the backend client cache to be cleared after rotation"


# --- client build with tier-0 dependencies -----------------------------------------


class _CapturingClient:
    last_config: dict[str, Any] | None = None

    def __init__(self, config: dict[str, Any]) -> None:
        type(self).last_config = config

    def read(self, path: str):  # pragma: no cover - not exercised here
        return None


class _Tier0Client:
    def __init__(self, config: dict[str, Any]) -> None:
        pass

    def read(self, path: str):
        return {"token": "resolved-from-tier0"} if path == "op" else None


@pytest.mark.asyncio
async def test_get_backend_client_for_resolves_tier0_refs(db_session: AsyncSession):
    reg.ensure_backends_loaded()
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="tier0_dep_test",
        display_name="T0",
        description="d",
        factory=_Tier0Client,
        config_schema={"type": "object"},
    )
    facade.register_backend_type(
        backend_type="tier1_main_test",
        display_name="T1",
        description="d",
        factory=_CapturingClient,
        config_schema={"type": "object"},
    )

    dep = _tier0_backend("boot")
    dep.type = "tier0_dep_test"
    dep.config = {"address": "http://x"}
    main = _tier0_backend("op")
    main.type = "tier1_main_test"
    main.config = {"token": "{{ secret('boot://op/token') }}"}
    db_session.add_all([dep, main])
    await db_session.commit()

    secret_clients.clear_backend_client_cache()
    _CapturingClient.last_config = None
    try:
        client = await secret_clients.get_backend_client_for(db_session, main)
        assert isinstance(client, _CapturingClient)
        assert _CapturingClient.last_config is not None
        assert _CapturingClient.last_config["token"] == "resolved-from-tier0"
    finally:
        secret_clients.clear_backend_client_cache()
        reg._BACKEND_TYPES.pop("tier0_dep_test", None)
        reg._BACKEND_TYPES.pop("tier1_main_test", None)


@pytest.mark.asyncio
async def test_get_backend_client_for_resolves_env_refs(db_session: AsyncSession, monkeypatch):
    """Backend configs are platform configuration: env() keeps working there."""
    reg.ensure_backends_loaded()
    reg.SecretBackendRegistry().register_backend_type(
        backend_type="env_ref_main_test",
        display_name="Env",
        description="d",
        factory=_CapturingClient,
        config_schema={"type": "object"},
    )
    monkeypatch.setenv("HEGEMONY_TEST_VAULT_TOKEN", "token-from-env")
    backend = _tier0_backend("envboot")
    backend.type = "env_ref_main_test"
    backend.config = {"token": "{{ env('HEGEMONY_TEST_VAULT_TOKEN') }}"}
    db_session.add(backend)
    await db_session.commit()

    secret_clients.clear_backend_client_cache()
    _CapturingClient.last_config = None
    try:
        client = await secret_clients.get_backend_client_for(db_session, backend)
        assert isinstance(client, _CapturingClient)
        assert _CapturingClient.last_config is not None
        assert _CapturingClient.last_config["token"] == "token-from-env"
    finally:
        secret_clients.clear_backend_client_cache()
        reg._BACKEND_TYPES.pop("env_ref_main_test", None)


class _StoreClient:
    """A bootstrap backend whose one secret the test can rotate behind the cache's back."""

    built: list["_StoreClient"] = []
    token = "first"

    def __init__(self, config):
        type(self).built.append(self)

    def read(self, _path):
        return {"token": type(self).token}


class _ConsumerClient:
    """A backend that signs in with whatever its config resolves to."""

    built: list["_ConsumerClient"] = []

    def __init__(self, config):
        self.config = config
        type(self).built.append(self)


@pytest.fixture
async def stored_backends(db_session: AsyncSession):
    """``boot`` (bootstrap), ``op`` (its token is a secret in ``boot``) and ``env``."""
    reg.ensure_backends_loaded()
    factories = {"store_test": _StoreClient, "consumer_test": _ConsumerClient}
    for backend_type, factory in factories.items():
        reg.SecretBackendRegistry().register_backend_type(
            backend_type=backend_type,
            display_name=backend_type,
            description="d",
            factory=factory,
            config_schema={"type": "object"},
        )
        factory.built = []
    _StoreClient.token = "first"
    for scheme, backend_type, config in (
        ("boot", "store_test", {}),
        ("op", "consumer_test", {"token": "{{ secret('boot://op/token') }}"}),
        ("env", "consumer_test", {"token": "{{ env('HEGEMONY_TEST_ENV_TOKEN') }}"}),
    ):
        backend = _tier0_backend(scheme)
        backend.type = backend_type
        backend.config = config
        db_session.add(backend)
    await db_session.commit()
    secret_clients.clear_backend_client_cache()
    yield
    secret_clients.clear_backend_client_cache()
    for backend_type in factories:
        reg._BACKEND_TYPES.pop(backend_type, None)


OP_REF = "{{ secret('op://git/token') }}"
ENV_REF = "{{ secret('env://git/token') }}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("stored_backends")
async def test_get_backend_clients_builds_what_a_reference_needs_once(
    db_session: AsyncSession, monkeypatch
) -> None:
    monkeypatch.setenv("HEGEMONY_TEST_ENV_TOKEN", "x")

    assert await secret_clients.get_backend_clients(db_session, [None, "{{ env('X') }}"]) == {}
    assert (_StoreClient.built, _ConsumerClient.built) == ([], [])

    first = await secret_clients.get_backend_clients(db_session, [OP_REF])
    again = await secret_clients.get_backend_clients(db_session, [OP_REF])
    assert first == {"op": _ConsumerClient.built[0]}
    assert again["op"].client is first["op"]
    # Only the backend holding its token was built besides it, and each just once.
    assert (len(_StoreClient.built), len(_ConsumerClient.built)) == (1, 1)

    # A scheme no backend has: the resolver's error lists the ones there are.
    unknown = await secret_clients.get_backend_clients(
        db_session, ["{{ secret('nope://git/token') }}"]
    )
    assert set(unknown) == {"boot", "op", "env"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("stored_backends")
async def test_get_backend_clients_replaces_a_client_whose_credential_was_rotated(
    db_session: AsyncSession, monkeypatch
) -> None:
    """Rotated where this process gets no invalidation: the store itself, the environment."""
    monkeypatch.setenv("HEGEMONY_TEST_ENV_TOKEN", "first")
    refs = [OP_REF, ENV_REF]
    before = await secret_clients.get_backend_clients(db_session, refs)
    assert [before[s].config["token"] for s in ("op", "env")] == ["first", "first"]

    _StoreClient.token = "second"
    monkeypatch.setenv("HEGEMONY_TEST_ENV_TOKEN", "second")
    after = await secret_clients.get_backend_clients(db_session, refs)
    assert [after[s].config["token"] for s in ("op", "env")] == ["second", "second"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("stored_backends")
async def test_a_cached_client_whose_sign_in_ended_is_replaced(
    db_session: AsyncSession, monkeypatch
) -> None:
    """A Vault token can be revoked before its lease ends, with no credential changed."""
    ended: set[int] = set()

    def read(self, path):
        if id(self) in ended or path == "denied":
            raise PermissionError("permission denied")
        return {"token": self.config["token"]}

    monkeypatch.setattr(_ConsumerClient, "read", read, raising=False)
    first = await secret_clients.get_backend_clients(db_session, [OP_REF])
    assert first["op"].read("git") == {"token": "first"}

    ended.add(id(first["op"]))
    again = await secret_clients.get_backend_clients(db_session, [OP_REF])
    assert again["op"].read("git") == {"token": "first"}
    assert len(_ConsumerClient.built) == 2

    # The new client is the cached one now. A read it fails as well stays an error.
    later = await secret_clients.get_backend_clients(db_session, [OP_REF])
    assert later["op"].client is _ConsumerClient.built[1]
    with pytest.raises(PermissionError):
        later["op"].read("denied")
    assert len(_ConsumerClient.built) == 3


async def _checked(db: AsyncSession, backend: SecretBackend) -> str | None:
    """What the background check finds."""
    return (await check_secret_backends(db, [backend], timeout=5))[backend.id]


async def _tested_by_hand(db: AsyncSession, backend: SecretBackend) -> str | None:
    """What the "Test connection" button finds."""
    return (await run_connectivity_test(backend.id, db)).message


@pytest.mark.parametrize("find_failure", [_checked, _tested_by_hand])
@pytest.mark.asyncio
@pytest.mark.usefixtures("stored_backends")
async def test_a_connection_test_does_not_fail_for_a_sign_in_that_ended(
    db_session: AsyncSession, monkeypatch, find_failure
) -> None:
    """It reports what a read would find, and a read signs in again."""
    ended: set[int] = set()
    refused = False

    def use(self, _path: str = "") -> dict[str, str]:
        if refused or id(self) in ended:
            raise PermissionError("permission denied")
        return {"token": "first"}

    monkeypatch.setattr(_StoreClient, "read", use)
    monkeypatch.setattr(_ConsumerClient, "test", use, raising=False)
    backend = await db_session.scalar(select(SecretBackend).where(SecretBackend.scheme == "op"))
    assert backend is not None
    assert await find_failure(db_session, backend) is None
    assert (len(_StoreClient.built), len(_ConsumerClient.built)) == (1, 1)

    # Both sign-ins ended early: the backend's, and that of the one holding its token.
    ended |= {id(_StoreClient.built[0]), id(_ConsumerClient.built[0])}
    assert await find_failure(db_session, backend) is None
    assert (len(_StoreClient.built), len(_ConsumerClient.built)) == (2, 2)

    # A backend that refuses every sign-in is failing, and is asked once per test
    # from then on: a store may lock an account after a few refusals.
    monkeypatch.setattr(_StoreClient, "read", lambda _self, _path: {"token": "first"})
    refused = True
    assert "permission denied" in (await find_failure(db_session, backend) or "")
    assert len(_ConsumerClient.built) == 3
    assert "permission denied" in (await find_failure(db_session, backend) or "")
    assert len(_ConsumerClient.built) == 4


@pytest.mark.asyncio
@pytest.mark.usefixtures("stored_backends")
async def test_a_client_built_across_an_invalidation_is_not_cached(
    db_session: AsyncSession, monkeypatch
) -> None:
    """Its credential was read before the rotation that dropped the cache."""
    monkeypatch.setenv("HEGEMONY_TEST_ENV_TOKEN", "x")
    build = _ConsumerClient.__init__

    def rotated_meanwhile(self, config) -> None:
        build(self, config)
        secret_clients.clear_backend_client_cache()

    monkeypatch.setattr(_ConsumerClient, "__init__", rotated_meanwhile)
    stale = await secret_clients.get_backend_clients(db_session, [ENV_REF])
    monkeypatch.setattr(_ConsumerClient, "__init__", build)
    fresh = await secret_clients.get_backend_clients(db_session, [ENV_REF])
    assert fresh["env"] is not stale["env"]
