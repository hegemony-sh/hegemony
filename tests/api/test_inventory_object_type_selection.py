# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A provider's object-type selection is validated against what its plugin serves."""

from __future__ import annotations

import pytest

from apps.api.services.inventory.object_type_selection import (
    normalize_object_type_selection,
    served_object_types,
)
from tests.inventory_fakes import (
    registered_object_type_provider_type,
    registered_token_provider_type,
)


def test_none_means_every_served_type() -> None:
    assert normalize_object_type_selection("netbox", None) is None


def test_selection_is_validated_against_the_plugin() -> None:
    with registered_object_type_provider_type("acme", "vlan", "ip_prefix"):
        assert served_object_types("acme") == ["ip_prefix", "vlan"]
        assert normalize_object_type_selection("acme", ["vlan", "vlan", " ip_prefix "]) == [
            "ip_prefix",
            "vlan",
        ]
        assert normalize_object_type_selection("acme", []) == []
        with pytest.raises(ValueError, match=r"rack.*it serves: ip_prefix, vlan"):
            normalize_object_type_selection("acme", ["rack", "vlan"])


def test_a_provider_serving_only_devices_and_sites_accepts_no_types() -> None:
    with registered_token_provider_type("plain"):
        assert served_object_types("plain") == []
        with pytest.raises(ValueError, match="no object types beyond devices and sites"):
            normalize_object_type_selection("plain", ["vlan"])


def test_an_unregistered_provider_type_is_not_second_guessed() -> None:
    # No plugin to ask: the selection is kept so a config exchange bundle for a
    # plugin installed later still imports.
    assert served_object_types("nosuch") is None
    assert normalize_object_type_selection("nosuch", ["b", "a"]) == ["a", "b"]


def test_devices_and_sites_are_never_selectable_however_they_are_offered() -> None:
    """The selection is for types *beyond* devices and sites, on both halves.

    The plugin's half already excludes them. The discovered half is newer and did not:
    a provider that describes itself now reports its devices and sites as object families
    like any other, so without this an update could store ``device`` in a field whose
    schema says it never holds one. Whether those tables are filled from a provider's own
    contract or from a bound family is the provider's answer, and an operator ticking a
    box could not change it either way.
    """
    with registered_object_type_provider_type("acme", "vlan"):
        assert normalize_object_type_selection(
            "acme", ["vlan"], discovered=["vlan", "device", "site", "netbox_dns.records"]
        ) == ["vlan"]
        # A family only the instance knows about is still admitted, which is the point
        # of passing the discovered set at all.
        assert normalize_object_type_selection(
            "acme", ["netbox_dns.records"], discovered=["netbox_dns.records"]
        ) == ["netbox_dns.records"]
        with pytest.raises(ValueError, match=r"device.*not served"):
            normalize_object_type_selection("acme", ["device"], discovered=["device", "site"])
