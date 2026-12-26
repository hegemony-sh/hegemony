# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory access-config validation keeps a device's gnmi scope.

The gnmi steps dial ``access_config.gnmi.port`` instead of the step's Port.
Before this scope was known here, a provider could not hand a device's gNMI
port over, and the local provider failed to list a device saved through the
API with one.
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.inventory.validation import (
    merge_access_config,
    validate_access_config,
)


def _validate(access_config: dict[str, Any], *, allow_raw_literals: bool = False) -> dict:
    return validate_access_config(
        access_config,
        provider_id="p1",
        provider_type="netbox",
        operation="query_devices",
        allow_raw_literals=allow_raw_literals,
    )


@pytest.mark.parametrize("allow_raw_literals", [False, True])
def test_validate_keeps_the_gnmi_port(allow_raw_literals: bool) -> None:
    """Provider devices and local devices saved through the API keep their port."""
    out = _validate({"gnmi": {"port": 57400}}, allow_raw_literals=allow_raw_literals)

    assert out == {"gnmi": {"port": 57400}}


@pytest.mark.parametrize(
    "block",
    [{"port": "57400"}, {"port": True}, {"port": 0}, {"port": 65536}, {"address": "x"}],
)
def test_gnmi_block_with_a_bad_port_or_unknown_key_is_refused(block: dict[str, Any]) -> None:
    """A port the gnmi steps could not dial fails here, not on every run."""
    with pytest.raises(InventoryProviderError):
        _validate({"gnmi": block})


def test_gnmi_scope_must_be_an_object() -> None:
    with pytest.raises(InventoryProviderError, match="'gnmi' must be an object"):
        _validate({"gnmi": 57400})


def _merge(descriptor: dict[str, Any] | None, defaults: dict[str, Any] | None) -> dict:
    return merge_access_config(
        descriptor,
        None,
        defaults,
        provider_id="p1",
        provider_type="netbox",
        operation="query_devices",
        identity_allows_raw=False,
    )


def test_merge_prefers_the_device_port_over_the_provider_default() -> None:
    merged = _merge({"gnmi": {"port": 9339}}, {"gnmi": {"port": 57400}})

    assert merged["gnmi"] == {"port": 9339}


def test_merge_falls_back_to_the_provider_default_port() -> None:
    merged = _merge({"ssh": {"port": 22}}, {"gnmi": {"port": 57400}})

    assert merged["gnmi"] == {"port": 57400}
    assert merged["ssh"]["port"] == 22
