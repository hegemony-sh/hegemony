# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract tests for the hegemony-inventory-sdk boundary.

Guards the properties out-of-tree plugins rely on: a single shared definition of the
provider contract/enums (identity-preserving re-exports), an agreed ABI version, and a
dependency-light SDK that never drags in the platform.
"""

from __future__ import annotations

import subprocess
import sys

import hegemony_inventory_sdk as sdk
from apps.api.services.inventory import (
    errors as errors_shim,
    provider as provider_shim,
    registry as registry_mod,
)
from hegemony_inventory_sdk import InventoryPluginRegistry, ObjectTypeSpec
from packages.core import enums as core_enums


def test_abi_version_is_shared_between_core_and_sdk() -> None:
    assert registry_mod.INVENTORY_PLUGIN_API_VERSION == sdk.SDK_ABI_VERSION
    assert registry_mod.PluginRegistry().api_version == sdk.SDK_ABI_VERSION


def test_core_and_sdk_inventory_enums_are_value_identical() -> None:
    # Core owns these enums (so foundational core/models/migrations never import the
    # inventory SDK); the SDK keeps its own value-identical copies so out-of-tree
    # providers depend only on the SDK. They interoperate by string value, so the value
    # sets must stay in lock-step. This parity test prevents drift between the two.
    pairs = [
        (core_enums.Capability, sdk.Capability),
        (core_enums.ResourceType, sdk.ResourceType),
        (core_enums.ProviderErrorCode, sdk.ProviderErrorCode),
        (core_enums.MaintenanceState, sdk.MaintenanceState),
    ]
    for core_enum, sdk_enum in pairs:
        assert {e.value for e in core_enum} == {e.value for e in sdk_enum}
        for member in core_enum:
            # str-enum value comparison holds across the two distinct classes
            assert member == sdk_enum(member.value)


def test_provider_and_error_shims_are_identity_preserving() -> None:
    assert provider_shim.InventoryProvider is sdk.InventoryProvider
    assert provider_shim.DeviceDescriptor is sdk.DeviceDescriptor
    assert provider_shim.SiteRef is sdk.SiteRef
    assert provider_shim.ProviderCallContext is sdk.ProviderCallContext
    assert errors_shim.InventoryProviderError is sdk.InventoryProviderError
    assert errors_shim.ProviderErrorEnvelope is sdk.ProviderErrorEnvelope


def test_core_plugin_registry_satisfies_sdk_protocol() -> None:
    assert isinstance(registry_mod.PluginRegistry(), InventoryPluginRegistry)


def test_sdk_is_dependency_light() -> None:
    """Importing the SDK must not pull in FastAPI, SQLAlchemy, or the app."""
    code = (
        "import sys, hegemony_inventory_sdk\n"
        "bad = [m for m in ('fastapi', 'sqlalchemy', 'apps', 'temporalio') if m in sys.modules]\n"
        "assert not bad, bad\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_object_type_registration_round_trip() -> None:
    spec = ObjectTypeSpec(id="sdk_contract_widget", display_name="Widget")
    registry_mod.PluginRegistry().register_object_type(spec)
    try:
        assert registry_mod.get_object_type("sdk_contract_widget") is spec
        assert spec in registry_mod.list_object_types()
    finally:
        registry_mod._OBJECT_TYPES.pop("sdk_contract_widget", None)
