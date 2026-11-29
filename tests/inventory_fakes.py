# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test doubles for the inventory ``PlatformServices`` boundary.

Provider unit tests inject these instead of the real platform services, so they exercise
provider logic without a DB session, secret backends, SSRF settings, or Git transport.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from apps.api.services.inventory.validation import (
    validate_access_config as _real_validate_access_config,
)
from hegemony_inventory_sdk import GitWorkdir, InventoryLimits


class TokenReferenceProviderConfig(BaseModel):
    """Minimal plugin-style provider config used by Hegemony integration tests."""

    model_config = ConfigDict(extra="forbid")

    url: str
    token_ref: str

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AccessDefaultsProviderConfig(TokenReferenceProviderConfig):
    """A plugin-style config that carries the access config projected devices start from.

    Mirrors the NetBox and Git plugins' ``default_access_config`` field so the host's
    save-time rule for it can be exercised without either plugin installed.
    """

    default_access_config: dict[str, Any] = Field(default_factory=dict)


class GitReferenceProviderConfig(BaseModel):
    """Plugin-style config carrying an ``x_reference`` git-repository UUID.

    Mirrors the git inventory provider's ``git_repo_id`` marker so sync adapter tests can
    exercise the portable ``git_repository`` alias without the out-of-tree git plugin
    installed in the test environment.
    """

    model_config = ConfigDict(extra="forbid")

    git_repo_id: UUID = Field(..., json_schema_extra={"x_reference": "git_repository"})
    branch: str = Field("main", min_length=1, max_length=255)
    path: str = Field(..., min_length=1, max_length=1024)

    def safe_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


@contextmanager
def registered_token_provider_type(provider_type: str) -> Iterator[None]:
    """Temporarily register a plugin-like provider type for app-layer tests."""
    with _registered_provider_type(provider_type, TokenReferenceProviderConfig):
        yield


@contextmanager
def registered_access_defaults_provider_type(provider_type: str) -> Iterator[None]:
    """Like :func:`registered_token_provider_type`, with a ``default_access_config``."""
    with _registered_provider_type(provider_type, AccessDefaultsProviderConfig):
        yield


@contextmanager
def registered_git_reference_provider_type(provider_type: str = "git") -> Iterator[None]:
    """Temporarily register a git-reference provider type (x_reference marker) for tests."""
    with _registered_provider_type(provider_type, GitReferenceProviderConfig):
        yield


@contextmanager
def registered_object_type_provider_type(provider_type: str, *object_types: str) -> Iterator[None]:
    """Like :func:`registered_token_provider_type`, but also serving ``object_types``."""
    with _registered_provider_type(
        provider_type,
        TokenReferenceProviderConfig,
        supported_resources=["device", "site", *object_types],
    ):
        yield


@contextmanager
def registered_object_type(
    object_type: str,
    *,
    display_name: str | None = None,
    plural: str | None = None,
    search_fields: tuple[str, ...] = (),
) -> Iterator[None]:
    """Temporarily register a plugin-like inventory object type.

    A spec is what the browse pages and the option source's search fields read,
    so a test covering either must register the type the way a plugin would.
    Assigns directly rather than through
    :meth:`PluginRegistry.register_object_type` so an already-registered type
    (an installed plugin's) can be shadowed and then restored.
    """
    from apps.api.services.inventory import registry as registry_mod
    from hegemony_inventory_sdk.objecttype import ObjectTypeSpec, ObjectTypeUIHints

    # Load plugins first: a later load would otherwise overwrite this entry.
    registry_mod.ensure_provider_modules_loaded()
    previous = registry_mod._OBJECT_TYPES.get(object_type)
    registry_mod._OBJECT_TYPES[object_type] = ObjectTypeSpec(
        id=object_type,
        display_name=display_name or object_type.replace("_", " ").title(),
        plural=plural,
        ui=ObjectTypeUIHints(search_fields=search_fields),
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._OBJECT_TYPES.pop(object_type, None)
        else:
            registry_mod._OBJECT_TYPES[object_type] = previous


@contextmanager
def unregistered_object_type(object_type: str) -> Iterator[None]:
    """Temporarily hide an inventory object type's spec, however it got registered.

    The counterpart of :func:`registered_object_type`, for a test that covers what
    happens when nothing declares a type. Without it the test's premise depends on
    which plugins the environment has installed.
    """
    from apps.api.services.inventory import registry as registry_mod

    # Load plugins first, or a later load would put the entry back mid-test.
    registry_mod.ensure_provider_modules_loaded()
    previous = registry_mod._OBJECT_TYPES.pop(object_type, None)
    try:
        yield
    finally:
        if previous is not None:
            registry_mod._OBJECT_TYPES[object_type] = previous


@contextmanager
def _registered_provider_type(
    provider_type: str,
    config_model: type[BaseModel],
    supported_resources: list[str] | None = None,
) -> Iterator[None]:
    from apps.api.services.inventory import registry as registry_mod
    from apps.api.services.inventory.registry import PluginRegistry

    # Load installed plugins before shadowing their names. Otherwise a first lookup
    # inside the override makes the real plugin fail duplicate registration and
    # leaves both its provider type and loaded-version metadata missing afterwards.
    registry_mod.ensure_provider_modules_loaded()
    previous = registry_mod._PROVIDER_TYPES.get(provider_type)
    registry_mod._PROVIDER_TYPES.pop(provider_type, None)
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name=provider_type.title(),
        description=f"Test {provider_type} provider",
        capabilities=["read", "query"],
        supported_resources=supported_resources or ["device", "site"],
        factory=lambda **_kwargs: object(),
        config_model=config_model,
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._PROVIDER_TYPES.pop(provider_type, None)
        else:
            registry_mod._PROVIDER_TYPES[provider_type] = previous


class FakeGitFetcher:
    """Returns a fixed working tree (e.g. a tmp_path) without any Git transport."""

    def __init__(self, *, path: str, head_sha: str = "0" * 40) -> None:
        self._workdir = GitWorkdir(path=path, head_sha=head_sha)

    async def get_workdir(
        self, *, git_repo_id: str, branch: str | None, operation: str
    ) -> GitWorkdir:
        return self._workdir


class FakePlatformServices:
    """In-memory ``PlatformServices`` for provider unit tests."""

    def __init__(
        self,
        *,
        token: str | None = None,
        provider_id: str = "test:primary",
        provider_type: str = "test",
        limits: InventoryLimits | None = None,
        git: FakeGitFetcher | None = None,
    ) -> None:
        self.token = token
        self._provider_id = provider_id
        self._provider_type = provider_type
        self.limits = limits or InventoryLimits(
            max_provider_pages=100, max_run_targets=1000, max_preview_devices=500
        )
        self.git = git or FakeGitFetcher(path="/nonexistent")

    async def resolve_secret_ref(self, ref: str | None, *, operation: str) -> str | None:
        if ref is None:
            return None
        return self.token

    async def validate_url(self, url: str, *, operation: str) -> str:
        # Test double: skip SSRF policy, but still enforce basic URL validity.
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            raise ValueError(f"Invalid URL: {url}")
        return parsed.hostname

    def validate_access_config(
        self,
        access_config: Mapping[str, Any] | None,
        *,
        operation: str,
        allow_raw_literals: bool = False,
    ) -> dict[str, Any]:
        # Preserve real fail-closed validation behavior.
        return _real_validate_access_config(
            access_config,
            provider_id=self._provider_id,
            provider_type=self._provider_type,
            operation=operation,
            allow_raw_literals=allow_raw_literals,
        )


class DiscoveringProvider:
    """A provider that answers for its instance, for platform-side discovery tests."""

    provider_type = "discoverer"

    def __init__(self, *, provider_id: str, result: Any) -> None:
        self.id = provider_id
        self._result = result
        from hegemony_inventory_sdk import Capability

        self.capabilities = frozenset({Capability.READ, Capability.DISCOVER})

    async def discover(self, *, context: Any) -> Any:
        return self._result


@contextmanager
def registered_discovering_provider_type(
    provider_type: str, result: Any, *, discovers: bool = True, resources: list[str] | None = None
) -> Iterator[None]:
    """Register a provider type whose instances return ``result`` from ``discover()``.

    ``discovers=False`` registers one that does not declare the capability, which is how
    a provider with a fixed shape -- Git, Git -- behaves.
    """
    from apps.api.services.inventory import registry as registry_mod
    from apps.api.services.inventory.registry import PluginRegistry
    from hegemony_inventory_sdk import Capability

    def factory(**kwargs: Any) -> Any:
        provider = DiscoveringProvider(provider_id=kwargs["provider_id"], result=result)
        provider.provider_type = provider_type
        if not discovers:
            provider.capabilities = frozenset({Capability.READ})
        return provider

    # Load installed plugins before shadowing their names. Otherwise a first lookup
    # inside the override makes the real plugin fail duplicate registration and
    # leaves both its provider type and loaded-version metadata missing afterwards.
    registry_mod.ensure_provider_modules_loaded()
    previous = registry_mod._PROVIDER_TYPES.get(provider_type)
    registry_mod._PROVIDER_TYPES.pop(provider_type, None)
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name=provider_type.title(),
        description=f"Test {provider_type} provider",
        capabilities=["read", *(["discover"] if discovers else [])],
        supported_resources=["device", "site", *(resources or [])],
        factory=factory,
        config_model=TokenReferenceProviderConfig,
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._PROVIDER_TYPES.pop(provider_type, None)
        else:
            registry_mod._PROVIDER_TYPES[provider_type] = previous
