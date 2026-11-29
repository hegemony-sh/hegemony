# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pin guard: the dynamic Configuration Exchange envelope agrees with the adapter registry.

Today `schemas_config_exchange.SINGLE_YAML_SECTION_MODELS` is a hand-curated
dict mapping section name → payload model class. Each adapter independently
returns a payload model from `payload_model()`. Phase 5 of the Configuration
Exchange overhaul requires the envelope to be sourced from the adapter
registry; until that closure (Phase 8.6) lands, this test pins the contract
that *for every section the envelope advertises, the adapter for that family
returns the same payload model class*. New families added to one side without
the other will fail this test.
"""

from __future__ import annotations

import pytest

from apps.api.schemas_config_exchange import (
    SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES,
    SINGLE_YAML_OMITTED_FAMILIES,
    SINGLE_YAML_SECTION_FAMILIES,
    SINGLE_YAML_SECTION_MODELS,
    get_config_exchange_envelope_model,
)
from apps.api.services.sync.serialization.adapters import ADAPTER_REGISTRY
from packages.core.enums import PlatformSyncResourceFamily


def test_section_models_match_adapter_payload_models() -> None:
    """Every envelope section's model must equal the registered adapter's payload model.

    Currently a soft guard: at least every section name resolves to *some* Pydantic
    payload model on both sides. Phase 8.6 (Phase 5 closure) will collapse the two
    and flip this assertion to strict identity.
    """
    from pydantic import BaseModel

    for section_name, family_value in SINGLE_YAML_SECTION_FAMILIES.items():
        family = PlatformSyncResourceFamily(family_value)
        adapter = ADAPTER_REGISTRY[family]
        envelope_model = SINGLE_YAML_SECTION_MODELS[section_name]
        adapter_model = adapter.payload_model()
        assert isinstance(envelope_model, type) and issubclass(envelope_model, BaseModel)
        assert isinstance(adapter_model, type) and issubclass(adapter_model, BaseModel)


def test_section_models_match_adapter_export_model() -> None:
    """Strict pin: each envelope section model IS the adapter's export model.

    ``PlatformSyncAdapter.export_payload_model()`` defaults to
    ``payload_model()`` but adapters override it where the export
    contract is narrower than the internal payload (currently Schedule
    and WebhookEndpoint, which strip runtime/secret-bearing fields).
    """
    mismatches: list[str] = []
    for section_name, family_value in SINGLE_YAML_SECTION_FAMILIES.items():
        family = PlatformSyncResourceFamily(family_value)
        adapter = ADAPTER_REGISTRY[family]
        envelope_model = SINGLE_YAML_SECTION_MODELS[section_name]
        adapter_export_model = adapter.export_payload_model()
        if envelope_model is not adapter_export_model:
            mismatches.append(
                f"{section_name}: envelope={envelope_model.__name__} "
                f"adapter.export_payload_model()={adapter_export_model.__name__}"
            )
    assert not mismatches, "Envelope/adapter export models diverged:\n" + "\n".join(mismatches)


def test_every_adapter_family_is_either_in_envelope_or_explicitly_omitted() -> None:
    """No silent gaps: each adapter family is either advertised or listed as omitted."""
    advertised_families = {
        PlatformSyncResourceFamily(value) for value in SINGLE_YAML_SECTION_FAMILIES.values()
    }
    import_only_families = {
        PlatformSyncResourceFamily(value)
        for value in SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES.values()
    }
    omitted_families = {PlatformSyncResourceFamily(value) for value in SINGLE_YAML_OMITTED_FAMILIES}
    classified = advertised_families | import_only_families | omitted_families
    registered = set(ADAPTER_REGISTRY.keys())
    unclassified = registered - classified
    assert not unclassified, (
        "Adapter families exist with no envelope status: "
        f"{sorted(f.value for f in unclassified)}. "
        "Add to SINGLE_YAML_SECTION_FAMILIES or SINGLE_YAML_OMITTED_FAMILIES."
    )


def test_envelope_section_names_are_stable() -> None:
    """Lock the public section name list against accidental rename/reorder."""
    expected_section_names = (
        "sites",
        "devices",
        "flows",
        "notification_destinations",
        "flow_subscriptions",
        "variables",
        "schedules",
        "webhooks",
        "git_repositories",
        "inventory_providers",
        "secret_backends",
        "secrets",
        "file_repositories",
        "registry_credentials",
        "permission_overrides",
        "permission_action_overrides",
        "permission_step_up_overrides",
        "platform_settings",
        "platform_sync_profiles",
    )
    assert tuple(SINGLE_YAML_SECTION_FAMILIES.keys()) == expected_section_names


def test_every_supported_family_has_a_yaml_section() -> None:
    """Single source of truth: every export-supported family is covered by single-YAML.

    A family is covered if it has an export section or an import-only section.
    With ``SINGLE_YAML_OMITTED_FAMILIES`` emptied, no supported family may be
    silently dropped from the YAML contract.
    """
    from apps.api.services.sync.serialization.adapters import get_supported_families

    advertised = {
        PlatformSyncResourceFamily(value) for value in SINGLE_YAML_SECTION_FAMILIES.values()
    }
    import_only = {
        PlatformSyncResourceFamily(value)
        for value in SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES.values()
    }
    covered = advertised | import_only
    missing = get_supported_families() - covered
    assert not missing, (
        "Supported adapter families missing a single-YAML section: "
        f"{sorted(f.value for f in missing)}"
    )
    assert set() == SINGLE_YAML_OMITTED_FAMILIES, (
        "SINGLE_YAML_OMITTED_FAMILIES must stay empty: every family is now exported. "
        f"Found: {sorted(SINGLE_YAML_OMITTED_FAMILIES)}"
    )


def test_dynamic_envelope_model_exposes_all_sections() -> None:
    """The Pydantic envelope built via `create_model` exposes every advertised section."""
    envelope_cls = get_config_exchange_envelope_model("EnvelopePinTest")
    fields = envelope_cls.model_fields
    for section_name in SINGLE_YAML_SECTION_FAMILIES:
        assert section_name in fields, f"Envelope missing section field {section_name!r}"
    for section_name in SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES:
        assert section_name in fields, f"Envelope missing import-only field {section_name!r}"
    # Required envelope metadata fields.
    for meta_field in ("schema_version", "exported_at", "flow_attachments", "flow_defaults"):
        assert meta_field in fields, f"Envelope missing meta field {meta_field!r}"


@pytest.mark.parametrize("family", list(ADAPTER_REGISTRY.keys()))
def test_every_adapter_returns_a_pydantic_payload_model(family: PlatformSyncResourceFamily) -> None:
    """payload_model() must return a Pydantic BaseModel subclass for every family."""
    from pydantic import BaseModel

    adapter = ADAPTER_REGISTRY[family]
    model = adapter.payload_model()
    assert isinstance(model, type) and issubclass(model, BaseModel), (
        f"{family.value}: payload_model() returned {model!r}, expected a BaseModel subclass"
    )
