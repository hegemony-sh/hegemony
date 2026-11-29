# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the secret-backend-types settings endpoint.

Mirrors ``tests/api/test_inventory_router.py::test_provider_types_excludes_local_internal_provider``
and ``tests/api/test_inventory_permissions.py`` for the analogous inventory provider-types route.
"""

import re
from pathlib import Path

import pytest

from apps.api.auth.permissions import VIEWER_ROLES, lookup_permission
from apps.api.routers import settings as settings_router
from apps.api.services.secret_backend_validation import SENSITIVE_FIELDS_BASELINE
from packages.core.secret_backends import registry as reg
from packages.core.secret_backends.registry import list_backend_types


@pytest.mark.asyncio
async def test_get_secret_backend_types_surfaces_registry_entries() -> None:
    response = await settings_router.get_secret_backend_types()

    expected_types = {info.backend_type for info in list_backend_types()}
    returned_types = {item.backend_type for item in response.items}
    assert expected_types <= returned_types

    assert any(item.backend_type.startswith("vault") for item in response.items), (
        "Expected at least one vault backend type to be registered"
    )
    for item in response.items:
        if item.backend_type.startswith("vault"):
            assert item.config_schema


@pytest.mark.asyncio
async def test_get_secret_backend_types_response_is_json_serializable() -> None:
    """Regression test: nested config_schema/default_config must not be a mappingproxy.

    ``BackendTypeInfo.config_schema``/``default_config`` are recursively frozen
    (``MappingProxyType`` + tuples). A backend type with a nested schema previously
    round-tripped as a ``mappingproxy`` past the top level, which crashed FastAPI's
    response serializer with ``PydanticSerializationError``.
    """
    reg.ensure_backends_loaded()

    def _factory(config: dict) -> object:  # pragma: no cover - not exercised here
        return object()

    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="nested_schema_test",
        display_name="Nested",
        description="test backend with nested schema",
        factory=_factory,
        config_schema={
            "type": "object",
            "properties": {"path": {"type": "string", "enum": ["a", "b"]}},
        },
        default_config={"nested": {"key": "value"}},
    )
    try:
        response = await settings_router.get_secret_backend_types()
        # Must not raise pydantic_core.PydanticSerializationError.
        response.model_dump_json()
    finally:
        reg._BACKEND_TYPES.pop("nested_schema_test", None)


@pytest.mark.asyncio
async def test_get_secret_backend_types_includes_hidden_types_with_flag() -> None:
    """Hidden types MUST stay in the response — the edit form resolves an existing
    backend's schema and display name from it; only create-time pickers filter them."""
    response = await settings_router.get_secret_backend_types()
    by_type = {item.backend_type: item for item in response.items}
    assert by_type["vault_kv2"].hidden is True
    assert by_type["vault"].hidden is False
    # The bundled internal backend runs on this type, so it must reach the picker.
    assert by_type["openbao"].hidden is False


def test_secret_backend_types_route_is_viewer_gated() -> None:
    rule = lookup_permission("GET", "/settings/secret-backend-types")
    assert rule is not None, "Missing RBAC rule for GET /settings/secret-backend-types"
    assert rule.policy == "roles"
    assert rule.required_roles == VIEWER_ROLES


@pytest.mark.asyncio
async def test_every_kv_v2_type_uses_the_org_folder_convention_in_the_ui() -> None:
    """The secret form keys the folder convention off backend *type*, not tag.

    A KV v2 type missing from that set does not degrade gracefully. The form falls
    through to its container branch, offers the mount's only top-level folder
    ("orgs"), and computes "orgs/<name>" -- which the API rejects with 422 "Secret
    folder belongs to another organization", since that path is inside the orgs/
    namespace but names no org. The one offered choice is the one that cannot work,
    so the secret is uncreatable through the UI. That is how ``openbao`` shipped
    broken, and this test is what would have caught it.

    ``kv_mount`` is the structural signal: every KV v2 backend has one, and the
    backends addressed as <container>/<item> (1Password) do not.
    """
    form = (
        Path(__file__).resolve().parents[2] / "apps" / "ui" / "src" / "pages" / "SecretForm.tsx"
    ).read_text(encoding="utf-8")
    declared = re.search(r"VAULT_CONVENTION_TYPES = new Set\(\[(.*?)\]\)", form, re.S)
    assert declared, "VAULT_CONVENTION_TYPES is gone or was reshaped; update this test"
    ui_types = set(re.findall(r"'([^']+)'", declared.group(1)))

    reg.ensure_backends_loaded()
    kv_v2_types = {
        info.backend_type
        for info in list_backend_types()
        if "kv_mount" in (info.config_schema or {}).get("properties", {})
    }
    missing = kv_v2_types - ui_types
    assert not missing, (
        f"{sorted(missing)} are KV v2 backends but are absent from "
        "VAULT_CONVENTION_TYPES in apps/ui/src/pages/SecretForm.tsx, so the secret "
        "form would compute an org-less folder the API refuses"
    )


@pytest.mark.asyncio
async def test_credential_path_fields_do_not_get_the_secret_picker() -> None:
    """A ``*_file`` field holds a path, so the form must not demand a placeholder.

    The UI decides between a plain text box and the secret/variable picker from
    ``x_secret_ref`` and, failing that, a guess at the field name. The guess matches
    on "secret", which caught ``api_secret_id_file`` while leaving ``api_role_id_file``
    a plain box -- two controls for the same kind of value, and the picker asking for
    a ``{{ }}`` expression the field cannot use. Its value must be a literal path,
    because the plugin re-reads that file on every login; that is what makes rotation
    reach a running process at all.

    The host already encodes the convention -- no ``*_file`` name appears in
    SENSITIVE_FIELDS_BASELINE -- so this asserts the UI agrees with it.
    """
    for name in SENSITIVE_FIELDS_BASELINE:
        assert not name.endswith("_file"), (
            "a *_file field names a path, not a credential; it must not require a "
            "placeholder expression"
        )

    form = (
        Path(__file__).resolve().parents[2]
        / "apps"
        / "ui"
        / "src"
        / "components"
        / "SchemaForm.tsx"
    ).read_text(encoding="utf-8")
    guess = re.search(r"function looksLikeSecret\(.*?\n\}", form, re.S)
    assert guess, "looksLikeSecret is gone or was reshaped; update this test"
    body = guess.group(0)
    file_guard = body.find("_file$")
    keyword_test = body.find("_ref$|secret|token|password")
    assert file_guard != -1, (
        "looksLikeSecret must exempt *_file fields, or a credential-path field is "
        "rendered as a secret reference"
    )
    assert file_guard < keyword_test, (
        "the *_file exemption must run before the keyword guess, or names like "
        "api_secret_id_file still match on 'secret'"
    )
    assert "declaredSecret !== false" in form, (
        "x_secret_ref: false must suppress the name guess, so a schema can correct it"
    )
