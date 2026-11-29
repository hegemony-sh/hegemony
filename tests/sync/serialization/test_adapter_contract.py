# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cross-family adapter contract tests.

Verifies — for every supported adapter in `ADAPTER_REGISTRY` — that the
`PlatformSyncAdapter` contract (`payload_model`, `validate`, `diff`) behaves
consistently. This covers all 14 families with one small, table-driven file
instead of a per-family DB-backed test (those exist for `flow` and `secret`;
`apply_upsert` round-trips per family remain TODO and are tracked in the
overhaul doc).

Failure of these tests indicates either:
- a new family adapter was added but no minimal payload was registered here, or
- the payload model's required-fields contract drifted, or
- `diff()` was overridden in a way that breaks NOOP/CREATE/UPDATE invariants.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters import ADAPTER_REGISTRY
from packages.core.enums import PlatformSyncChangeKind, PlatformSyncResourceFamily

# Minimal valid payloads per family. Keys are the enum *value* (string).
# When adding a new family, add its minimal payload here so the contract
# test continues to cover every supported adapter.
_MINIMAL_PAYLOADS: dict[str, dict] = {
    "variable": {"name": "v1", "value": "hello"},
    "site": {"name": "s1"},
    "git_repository": {"name": "r1", "url": "git@example.com:r/r.git"},
    "flow": {"name": "f1", "definition": {"graph": {"nodes": [], "edges": []}}},
    "device": {"name": "d1", "mgmt_host": "10.0.0.1"},
    "schedule": {"name": "sch1"},
    "notification_destination": {"name": "n1", "type": "email", "config_json": {}},
    "webhook_endpoint": {"name": "w1"},
    "flow_notification_subscription": {
        "flow": "f1",
        "destination": "n1",
        "event": "run.failed",
    },
    "secret": {"name": "sec1"},
    "secret_backend": {"tag": "b1"},
    "file_repository": {"name": "fr1"},
    "registry_credential": {
        "host": "ghcr.io",
        "username": "robot",
        "password_ref": "{{ secret('vault://orgs/default/secrets/ghcr/token') }}",
    },
    "permission_override": {"method": "GET", "path": "/api/foo", "policy": "admin"},
    "permission_action_override": {"action": "flow:view", "policy": "admin"},
    "permission_step_up_override": {"action": "flow:manage", "required": True},
    "platform_setting": {"key": "maintenance_run_event_retention_days", "value": 30},
    "inventory_provider_config": {
        "name": "p1",
        "provider_type": "netbox",
        "enabled": True,
        "config": {
            "url": "https://nb.example.invalid",
            "token_ref": "{{ env('NB') }}",
        },
    },
    "platform_sync_profile": {
        "name": "psp1",
        "mode": "backup",
        "git_repository": "r1",
        "branch": "main",
        "base_path": "platform/sync",
    },
}


def _supported_families() -> list[PlatformSyncResourceFamily]:
    return [fam for fam, ad in ADAPTER_REGISTRY.items() if ad.supported]


def test_minimal_payloads_cover_every_supported_family() -> None:
    """No silent gaps: each supported adapter must have a sample payload below."""
    missing = [fam.value for fam in _supported_families() if fam.value not in _MINIMAL_PAYLOADS]
    assert not missing, (
        f"Missing minimal payloads for supported families: {missing}. "
        "Add them to _MINIMAL_PAYLOADS in this file."
    )


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_payload_model_returns_pydantic_subclass(family: PlatformSyncResourceFamily) -> None:
    adapter = ADAPTER_REGISTRY[family]
    model = adapter.payload_model()
    assert isinstance(model, type) and issubclass(model, BaseModel)


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_validate_accepts_minimal_payload(family: PlatformSyncResourceFamily) -> None:
    adapter = ADAPTER_REGISTRY[family]
    payload = _MINIMAL_PAYLOADS[family.value]
    instance = adapter.validate(payload)
    assert isinstance(instance, adapter.payload_model())


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_validate_round_trips_through_model_dump(family: PlatformSyncResourceFamily) -> None:
    """validate(model.model_dump()) is idempotent — locks adapter <-> envelope contract."""
    adapter = ADAPTER_REGISTRY[family]
    payload = _MINIMAL_PAYLOADS[family.value]
    first = adapter.validate(payload)
    dumped = first.model_dump(mode="json")
    second = adapter.validate(dumped)
    assert second.model_dump(mode="json") == dumped


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_diff_returns_create_when_no_live_state(family: PlatformSyncResourceFamily) -> None:
    adapter = ADAPTER_REGISTRY[family]
    desired = adapter.validate(_MINIMAL_PAYLOADS[family.value])
    assert adapter.diff(desired, None) == PlatformSyncChangeKind.CREATE


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_diff_returns_noop_when_live_matches(family: PlatformSyncResourceFamily) -> None:
    adapter = ADAPTER_REGISTRY[family]
    desired = adapter.validate(_MINIMAL_PAYLOADS[family.value])
    live = desired.model_dump()
    assert adapter.diff(desired, live) == PlatformSyncChangeKind.NOOP


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_diff_returns_update_when_live_differs(family: PlatformSyncResourceFamily) -> None:
    adapter = ADAPTER_REGISTRY[family]
    desired = adapter.validate(_MINIMAL_PAYLOADS[family.value])
    live = desired.model_dump()
    # Inject a sentinel field that cannot match the model dump exactly.
    live = {**live, "__drift_sentinel__": "changed"}
    assert adapter.diff(desired, live) == PlatformSyncChangeKind.UPDATE


@pytest.mark.parametrize("family", _supported_families(), ids=lambda f: f.value)
def test_validate_rejects_empty_payload(family: PlatformSyncResourceFamily) -> None:
    """At least one required field per family — empty dict must always fail."""
    adapter = ADAPTER_REGISTRY[family]
    model = adapter.payload_model()
    required = model.model_json_schema().get("required") or []
    if not required:
        pytest.skip(f"{family.value}: payload model has no required fields")
    with pytest.raises((ValidationError, PlatformSyncError)):
        adapter.validate({})
